# -*- coding: utf-8 -*-
"""KYDAS4801A Servo Motor Position Controller & PPI Beam Sweep Worker.

Provides both Auto Scan and Manual Target positioning with state persistence in servo_state.json.

Titik tengah (90 deg) TIDAK di-hardcode. Saat worker pertama kali terhubung, posisi motor
saat itu dibaca (ED 08) dan dipakai sebagai titik tengah ("center_counts"). Semua target
dihitung relatif terhadap titik itu dengan skala SERVO_COUNTS_PER_DEG:
    counts = center + (90 - derajat) * SERVO_COUNTS_PER_DEG
Counts positif = kiri (sudut mengecil), counts negatif = kanan (sudut membesar).
Saat motor STOP, motor kembali ke titik tengah (90 deg). Karena motor selalu parkir di 90 deg
saat mati, posisi saat aplikasi dibuka = titik tengah. Pastikan antena di 90 deg sebelum
menjalankan aplikasi (bisa diatur lewat centering_tool.py).

Centering dari main app: selama motor STOP, :func:`jog_antenna` menggeser antena kiri/kanan.
Pergeseran itu memindahkan titik tengah (``center_counts``) ikut bersama motor, jadi posisi
baru langsung menjadi 90 deg dan sudut PPI tidak berubah. Selama STOP, PPI selalu menampilkan
90 deg; sudut PPI hanya bergerak saat motor di-Start.
"""

import json
import math
import os
import queue
import threading
import time
from typing import Optional, Dict, Any

import serial

from config import (
    SERIAL_PORT as DEFAULT_COM_PORT,
    BAUD_RATE as DEFAULT_BAUD_RATE,
    PROJECT_ROOT,
    SERVO_COUNTS_PER_DEG,
    SERVO_POSITION_TOLERANCE,
    SERVO_POLL_INTERVAL,
    RADAR_SWEEP_ANGLE_MIN,
    RADAR_SWEEP_ANGLE_MAX,
)

# --- Hardware Constants (KYDAS4801A) ---
COUNTS_PER_DEG = SERVO_COUNTS_PER_DEG    # ~2166.67 counts per derajat antena
HOME_DEG = 90.0                          # titik tengah / home

# Batas Sektor Radar (30 deg di Kiri sampai 150 deg di Kanan)
SWEEP_MIN_DEG = RADAR_SWEEP_ANGLE_MIN    # 30.0 degrees (Kiri)
SWEEP_MAX_DEG = RADAR_SWEEP_ANGLE_MAX    # 150.0 degrees (Kanan)

POSITION_TOLERANCE = SERVO_POSITION_TOLERANCE        # 150 counts (~0.07 deg)

POLL_INTERVAL = SERVO_POLL_INTERVAL      # ~12.5 Hz angle refresh rate
RESPONSE_TIMEOUT = 1.0                   # Response deadline for query

STATE_FILE = str(PROJECT_ROOT / "servo_state.json")

MAX_JOG_DEG = 180.0                      # batas total geser centering: +-1/2 putaran antena
JOG_STEP_OPTIONS_DEG = (0.1, 0.5, 1.0, 5.0)

QUERY_POSITION = bytes.fromhex("ED 08 00 00 00 00 00 00")
DISABLE_PACKET = bytes.fromhex("E0 00 00 00 00 00 00 00")


def counts_to_degrees(position: int, center: int) -> float:
    """Map encoder counts to angle in degrees, relatif terhadap titik tengah ``center`` (= 90 deg).

    counts positif dari center -> sudut mengecil (kiri), counts negatif -> sudut membesar (kanan).
    """
    deg = HOME_DEG - (float(position) - float(center)) / COUNTS_PER_DEG
    return max(0.0, min(180.0, deg))


def degrees_to_counts(degrees: float, center: int) -> int:
    """Map angle in degrees to target counts, relatif terhadap titik tengah ``center`` (= 90 deg)."""
    deg = max(0.0, min(180.0, float(degrees)))
    return int(round(center + (HOME_DEG - deg) * COUNTS_PER_DEG))


def disable_servo(ser: serial.Serial) -> bool:
    """Send emergency disable command to servo driver."""
    try:
        ser.write(DISABLE_PACKET)
        ser.flush()
        print("[servo] Perintah DISABLE terkirim ke driver KYDAS4801A.")
        return True
    except Exception as err:
        print(f"[servo] Gagal mengirim DISABLE: {err}")
        return False


def send_position(ser: serial.Serial, position: int) -> bool:
    """Send absolute 32-bit signed big-endian position target."""
    try:
        pos_int = int(position)
        packet = bytes.fromhex("E0 01 00 00") + pos_int.to_bytes(4, byteorder="big", signed=True)
        ser.write(packet)
        ser.flush()
        return True
    except Exception as err:
        print(f"[servo] Gagal mengirim target posisi: {err}")
        return False


def read_position(
    ser: serial.Serial,
    timeout: float = RESPONSE_TIMEOUT,
    stop_event: Optional[threading.Event] = None
) -> Optional[int]:
    """Query cumulative position from driver response (ED 08 + 4 bytes)."""
    if stop_event and stop_event.is_set():
        return None

    try:
        ser.reset_input_buffer()
        ser.write(QUERY_POSITION)
        ser.flush()

        buffer = bytearray()
        deadline = time.monotonic() + timeout

        while time.monotonic() < deadline:
            if stop_event and stop_event.is_set():
                return None

            data = ser.read(1)
            if not data:
                continue

            buffer.extend(data)
            header_idx = buffer.find(b"\xED\x08")
            if header_idx >= 0 and len(buffer) >= header_idx + 6:
                frame = buffer[header_idx:header_idx + 6]
                pos_bytes = frame[2:6]
                return int.from_bytes(pos_bytes, byteorder="big", signed=True)

            if len(buffer) > 64:
                del buffer[:-5]

    except Exception:
        pass

    return None


# --- Centering (geser antena saat motor STOP) ---
_jog_queue: "queue.Queue[float]" = queue.Queue()
_centering_lock = threading.Lock()
_centering_status: Dict[str, Any] = {
    "connected": False,   # driver servo terhubung (bukan mode simulasi)
    "offset_deg": 0.0,    # total geser titik tengah sejak aplikasi dibuka (+ = kanan)
    "msg": "",
}


def _set_centering_status(**kwargs: Any) -> None:
    with _centering_lock:
        _centering_status.update(kwargs)


def get_centering_status() -> Dict[str, Any]:
    """Snapshot status centering untuk UI: connected, offset_deg, msg."""
    with _centering_lock:
        return dict(_centering_status)


def jog_antenna(delta_deg: float) -> bool:
    """Minta antena digeser ``delta_deg`` derajat (+ = kanan, - = kiri) sebagai titik tengah baru.

    Hanya berlaku saat motor STOP; saat RUNNING permintaan ditolak (return False).
    """
    if is_servo_running():
        _set_centering_status(msg="Stop motor dulu sebelum menggeser antena.")
        return False
    _jog_queue.put(float(delta_deg))
    return True


def _drain_jog_queue() -> float:
    total = 0.0
    while True:
        try:
            total += _jog_queue.get_nowait()
        except queue.Empty:
            return total


def apply_jog(center: int, origin: int, delta_deg: float) -> int:
    """Titik tengah baru setelah geser ``delta_deg`` (+ = kanan = counts negatif).

    Total geser dari ``origin`` (titik tengah awal) dibatasi +-MAX_JOG_DEG.
    """
    limit = MAX_JOG_DEG * COUNTS_PER_DEG
    wanted = center - delta_deg * COUNTS_PER_DEG
    return int(round(max(origin - limit, min(origin + limit, wanted))))


def get_servo_state() -> Dict[str, Any]:
    """Read current desired state from state file."""
    default_state = {
        "running": False,
        "mode": "scan",
        "target_deg": 90.0,
        "updated_at": time.time(),
    }
    if not os.path.exists(STATE_FILE):
        return default_state

    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, dict):
                return {**default_state, **data}
    except Exception:
        pass
    return default_state


def set_servo_running(running: bool) -> None:
    """Start or stop servo motor operation."""
    state = get_servo_state()
    state["running"] = bool(running)
    if not running:
        # Saat motor dimatikan (STOP), reset target ke posisi awal 90 derajat
        state["target_deg"] = 90.0
    state["updated_at"] = time.time()
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f)
        print(f"[servo] State updated: {'MULAI (RUNNING)' if running else 'STOP (STANDBY - Posisi 90 deg)'}")
    except Exception as e:
        print(f"[servo] Failed to write servo state: {e}")


def is_servo_running() -> bool:
    """Check whether servo is currently running."""
    return bool(get_servo_state().get("running", False))


def reset_servo_state_on_startup() -> None:
    """Ensure servo always starts at 90 degrees and in STOPPED/STANDBY mode on application launch."""
    state = {
        "running": False,
        "mode": "scan",
        "target_deg": 90.0,
        "updated_at": time.time(),
    }
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f)
    except Exception:
        pass


def set_servo_target_degrees(degrees: float) -> None:
    """Set manual target position in degrees and switch to manual mode."""
    clamped_deg = max(SWEEP_MIN_DEG, min(SWEEP_MAX_DEG, float(degrees)))
    state = get_servo_state()
    state["mode"] = "manual"
    state["target_deg"] = float(clamped_deg)
    state["updated_at"] = time.time()
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f)
        print(f"[servo] Manual target updated: {clamped_deg:.1f} deg")
    except Exception as e:
        print(f"[servo] Failed to write servo state: {e}")


def set_servo_mode(mode: str) -> None:
    """Switch mode between 'scan' and 'manual'."""
    state = get_servo_state()
    state["mode"] = "scan" if mode.lower() == "scan" else "manual"
    state["updated_at"] = time.time()
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f)
        print(f"[servo] Mode changed to: {state['mode']}")
    except Exception as e:
        print(f"[servo] Failed to update servo mode: {e}")


def run_servo_angle_worker(
    ppi_queue: queue.Queue,
    stop_event: threading.Event,
    port: Optional[str] = None,
    baudrate: int = DEFAULT_BAUD_RATE,
) -> None:
    """Worker thread controlling servo motor and feeding azimuth angles to PPI."""
    target_port = port or DEFAULT_COM_PORT
    sim_angle = 90.0
    sim_dir = 1.0
    sim_speed = 25.0
    last_sim_time = time.time()
    last_port_retry = 0.0
    center_counts: Optional[int] = None  # titik tengah (90 deg), diambil sekali saat pertama terhubung
    origin_counts: Optional[int] = None  # titik tengah awal, acuan batas geser centering

    # Pastikan state awal selalu pada posisi 90 derajat dalam status STOPPED
    reset_servo_state_on_startup()

    print(f"[servo] Menginisialisasi servo controller pada port {target_port} ({baudrate} baud)...")
    print("[servo] Status awal: MOTOR STOPPED - Posisi awal 90 deg.")

    while not stop_event.is_set():
        try:
            with serial.Serial(
                port=target_port,
                baudrate=baudrate,
                bytesize=serial.EIGHTBITS,
                parity=serial.PARITY_NONE,
                stopbits=serial.STOPBITS_ONE,
                timeout=0.1
            ) as ser:
                print(f"[servo] Berhasil terhubung ke driver servo KYDAS4801A pada {target_port}!")
                time.sleep(0.3)

                current_position = read_position(ser, timeout=1.5, stop_event=stop_event)
                if current_position is None:
                    time.sleep(1.0)
                    continue

                # Titik tengah = posisi motor saat pertama terhubung (motor parkir di 90 deg saat mati).
                # Tidak diambil ulang saat reconnect supaya tidak bergeser ke tengah sapuan.
                if center_counts is None:
                    center_counts = current_position
                    origin_counts = current_position
                    print(f"[servo] Titik tengah (90 deg) = {center_counts} counts (posisi motor saat ini).")
                center = center_counts
                _drain_jog_queue()  # buang geser yang diklik saat belum terhubung
                _set_centering_status(connected=True, msg="")
                target_sweep_min = degrees_to_counts(SWEEP_MIN_DEG, center)  # kiri (30 deg)
                target_sweep_max = degrees_to_counts(SWEEP_MAX_DEG, center)  # kanan (150 deg)

                # Aktifkan servo dan tahan di titik tengah (90 deg)
                print(f"[servo] Mengarahkan motor ke posisi awal 90 deg ({center} counts)...")
                send_position(ser, center)
                last_sent_target = center
                last_command_time = time.monotonic()

                # Motor STOP: PPI dikunci di 90 deg
                ppi_queue.put({"type": "sweep", "angle": HOME_DEG})

                scan_target = target_sweep_max
                was_running = False
                last_active_mode = None

                while not stop_event.is_set():
                    state = get_servo_state()
                    is_running = state.get("running", False)
                    active_mode = state.get("mode", "scan")

                    # KONDISI MOTOR MATI (STOP / STANDBY)
                    if not is_running:
                        # Centering: geser antena = geser titik tengah ikut bersama motor
                        jog = _drain_jog_queue()
                        if jog:
                            new_center = apply_jog(center, origin_counts, jog)
                            wanted = center - jog * COUNTS_PER_DEG
                            msg = "" if abs(new_center - wanted) < 1 else (
                                f"Batas geser +-{MAX_JOG_DEG:.0f} deg tercapai.")
                            center = center_counts = new_center
                            target_sweep_min = degrees_to_counts(SWEEP_MIN_DEG, center)
                            target_sweep_max = degrees_to_counts(SWEEP_MAX_DEG, center)
                            _set_centering_status(
                                offset_deg=(origin_counts - center) / COUNTS_PER_DEG, msg=msg)
                            print(f"[servo] Centering: titik tengah (90 deg) = {center} counts")

                        desired_target = center
                        now = time.monotonic()
                        if last_sent_target != desired_target or (now - last_command_time > 2.0):
                            send_position(ser, desired_target)
                            last_sent_target = desired_target
                            last_command_time = now

                        if was_running:
                            was_running = False
                            last_active_mode = None
                            print("[servo] Motor STOP -> Kembali ke posisi awal 90 deg.")

                        # Posisi riil tetap dibaca, tapi sudut PPI dikunci di 90 deg selama STOP
                        pos = read_position(ser, timeout=0.08, stop_event=stop_event)
                        if pos is not None:
                            current_position = pos
                            ppi_queue.put({"type": "sweep", "angle": HOME_DEG})

                        time.sleep(POLL_INTERVAL)
                        continue

                    # KONDISI MOTOR NYALA (RUNNING)
                    _drain_jog_queue()  # geser antena hanya berlaku saat STOP
                    if not was_running:
                        was_running = True
                        print(f"[servo] Motor NYALA (MULAI) dari posisi awal 90 deg - Mode: {active_mode}")
                        last_sent_target = None
                        if active_mode == "scan":
                            scan_target = target_sweep_max if counts_to_degrees(current_position, center) <= 90.0 else target_sweep_min
                        last_active_mode = active_mode

                    # Deteksi pergantian mode saat motor sedang berjalan
                    if active_mode != last_active_mode:
                        print(f"[servo] Mode aktif berganti: {last_active_mode} -> {active_mode}")
                        last_sent_target = None
                        if active_mode == "scan":
                            scan_target = target_sweep_max if counts_to_degrees(current_position, center) <= 90.0 else target_sweep_min
                        last_active_mode = active_mode

                    if active_mode == "manual":
                        desired_target = degrees_to_counts(float(state.get("target_deg", 90.0)), center)
                    else:
                        desired_target = scan_target

                    # Kirim perintah target jika berubah atau periodik
                    now = time.monotonic()
                    if desired_target != last_sent_target or (now - last_command_time > 2.0):
                        send_position(ser, desired_target)
                        last_sent_target = desired_target
                        last_command_time = now

                    pos = read_position(ser, timeout=0.08, stop_event=stop_event)
                    if pos is not None:
                        current_position = pos
                        deg = counts_to_degrees(current_position, center)
                        ppi_queue.put({"type": "sweep", "angle": deg})

                        if active_mode == "scan":
                            reached = False
                            if scan_target == target_sweep_max:
                                if target_sweep_max >= target_sweep_min:
                                    reached = current_position >= (target_sweep_max - POSITION_TOLERANCE)
                                else:
                                    reached = current_position <= (target_sweep_max + POSITION_TOLERANCE)
                            elif scan_target == target_sweep_min:
                                if target_sweep_min <= target_sweep_max:
                                    reached = current_position <= (target_sweep_min + POSITION_TOLERANCE)
                                else:
                                    reached = current_position >= (target_sweep_min - POSITION_TOLERANCE)
                            if abs(scan_target - current_position) <= POSITION_TOLERANCE:
                                reached = True

                            if reached:
                                scan_target = target_sweep_min if scan_target == target_sweep_max else target_sweep_max
                                last_sent_target = None
                                time.sleep(0.08)

                    time.sleep(POLL_INTERVAL)

                send_position(ser, center)
                time.sleep(0.2)
                disable_servo(ser)
                break

        except (serial.SerialException, OSError) as e:
            _set_centering_status(connected=False)
            _drain_jog_queue()
            now = time.time()
            if now - last_port_retry > 5.0:
                print(f"[servo] Port {target_port} tidak merespons ({e}). Menjalankan simulasi azimuth...")
                last_port_retry = now

            state = get_servo_state()
            is_running = state.get("running", False)
            active_mode = state.get("mode", "scan")

            now_t = time.time()
            dt = now_t - last_sim_time
            last_sim_time = now_t

            # Mode simulasi
            if is_running:
                if active_mode == "manual":
                    tgt = float(state.get("target_deg", 90.0))
                    diff = tgt - sim_angle
                    step = math.copysign(min(abs(diff), sim_speed * dt), diff)
                    sim_angle += step
                else:
                    sim_angle += sim_dir * sim_speed * dt
                    if sim_angle >= SWEEP_MAX_DEG:
                        sim_angle = SWEEP_MAX_DEG
                        sim_dir = -1.0
                    elif sim_angle <= SWEEP_MIN_DEG:
                        sim_angle = SWEEP_MIN_DEG
                        sim_dir = 1.0
            else:
                # Motor MATI: PPI dikunci di 90 derajat
                sim_angle = HOME_DEG

            try:
                ppi_queue.put_nowait({"type": "sweep", "angle": sim_angle})
            except queue.Full:
                pass

            stop_event.wait(0.04)

    _set_centering_status(connected=False)
    print("[servo] Worker servo controller selesai.")
