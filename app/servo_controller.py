# -*- coding: utf-8 -*-
"""KYDAS4801A Servo Motor Position Controller & PPI Beam Sweep Worker.

Provides both Auto Scan and Manual Target positioning with state persistence in servo_state.json.

Titik tengah (90 deg) diambil dari kalibrasi permanen di ``servo_calibration.json`` (dibuat lewat
``centering_tool.py``) karena encoder absolut multi-turn menyimpan posisi secara permanen dengan
baterai. Jika ``servo_calibration.json`` belum ada atau dihapus (misalnya saat baterai habis dan
ingin kalibrasi manual sementara), worker otomatis fallback memakai posisi motor saat pertama
terhubung (ED 08) sebagai titik tengah ("center_counts").

Semua target dihitung relatif terhadap titik tengah itu dengan skala SERVO_COUNTS_PER_DEG:
    counts = center + (90 - derajat) * SERVO_COUNTS_PER_DEG
Counts positif = kiri (sudut mengecil), counts negatif = kanan (sudut membesar).
Saat motor STOP, motor kembali ke titik tengah (90 deg).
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
COUNTS_PER_DEG = SERVO_COUNTS_PER_DEG    # ~29127.11 counts per derajat antena
HOME_DEG = 90.0                          # titik tengah / home

# Batas Sektor Radar (30 deg di Kiri sampai 150 deg di Kanan)
SWEEP_MIN_DEG = RADAR_SWEEP_ANGLE_MIN    # 30.0 degrees (Kiri)
SWEEP_MAX_DEG = RADAR_SWEEP_ANGLE_MAX    # 150.0 degrees (Kanan)

POSITION_TOLERANCE = SERVO_POSITION_TOLERANCE        # 2000 counts (~0.07 deg)

POLL_INTERVAL = SERVO_POLL_INTERVAL      # ~12.5 Hz angle refresh rate
RESPONSE_TIMEOUT = 1.0                   # Response deadline for query

STATE_FILE = str(PROJECT_ROOT / "servo_state.json")
CALIBRATION_FILE = str(PROJECT_ROOT / "servo_calibration.json")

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


def load_calibrated_center(path: Optional[str] = None) -> Optional[int]:
    """Read permanent center_counts (90 deg) from calibration file, or None if not calibrated."""
    cal_path = path or CALIBRATION_FILE
    if not os.path.exists(cal_path):
        return None
    try:
        with open(cal_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and "center_counts" in data:
            val = data["center_counts"]
            if isinstance(val, int) and not isinstance(val, bool):
                return val
    except Exception as e:
        print(f"[servo] Gagal membaca kalibrasi permanen ({cal_path}): {e}")
    return None


def save_calibrated_center(center_counts: int, path: Optional[str] = None) -> bool:
    """Persist permanent center_counts (90 deg) to calibration file."""
    cal_path = path or CALIBRATION_FILE
    payload = {
        "center_counts": int(center_counts),
        "updated_at": time.time(),
    }
    try:
        with open(cal_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
        print(f"[servo] Kalibrasi permanen (90 deg) disimpan: {int(center_counts)} counts -> {cal_path}")
        return True
    except Exception as e:
        print(f"[servo] Gagal menyimpan kalibrasi permanen ({cal_path}): {e}")
        return False


def clear_calibrated_center(path: Optional[str] = None) -> bool:
    """Remove permanent calibration file so worker falls back to startup motor position."""
    cal_path = path or CALIBRATION_FILE
    if not os.path.exists(cal_path):
        return True
    try:
        os.remove(cal_path)
        print(f"[servo] Kalibrasi permanen dihapus ({cal_path}).")
        return True
    except Exception as e:
        print(f"[servo] Gagal menghapus kalibrasi permanen ({cal_path}): {e}")
        return False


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

                # Titik tengah = kalibrasi permanen (servo_calibration.json) jika ada;
                # jika belum ada / dihapus, fallback ke posisi motor saat pertama terhubung.
                # Tidak diambil ulang saat reconnect supaya tidak bergeser di tengah sapuan.
                if center_counts is None:
                    saved_center = load_calibrated_center()
                    if saved_center is not None:
                        center_counts = saved_center
                        init_deg_now = counts_to_degrees(current_position, center_counts)
                        print(
                            f"[servo] Titik tengah (90 deg) permanen = {center_counts} counts "
                            f"(posisi motor saat ini: {current_position} counts / {init_deg_now:.1f} deg)."
                        )
                    else:
                        center_counts = current_position
                        print(
                            f"[servo] Belum ada kalibrasi permanen; titik tengah (90 deg) = "
                            f"{center_counts} counts (posisi motor saat ini)."
                        )
                center = center_counts
                target_sweep_min = degrees_to_counts(SWEEP_MIN_DEG, center)  # kiri (30 deg)
                target_sweep_max = degrees_to_counts(SWEEP_MAX_DEG, center)  # kanan (150 deg)

                # Aktifkan servo dan tahan di titik tengah (90 deg)
                print(f"[servo] Mengarahkan motor ke posisi awal 90 deg ({center} counts)...")
                send_position(ser, center)
                last_sent_target = center
                last_command_time = time.monotonic()

                init_angle = counts_to_degrees(current_position, center)
                ppi_queue.put({"type": "sweep", "angle": init_angle})

                scan_target = target_sweep_max
                was_running = False
                last_active_mode = None

                while not stop_event.is_set():
                    state = get_servo_state()
                    is_running = state.get("running", False)
                    active_mode = state.get("mode", "scan")

                    # KONDISI MOTOR MATI (STOP / STANDBY)
                    if not is_running:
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

                        # Monitoring sudut riil motor untuk pembaruan garis sweep PPI
                        pos = read_position(ser, timeout=0.08, stop_event=stop_event)
                        if pos is not None:
                            current_position = pos
                            deg = counts_to_degrees(current_position, center)
                            ppi_queue.put({"type": "sweep", "angle": deg})

                        time.sleep(POLL_INTERVAL)
                        continue

                    # KONDISI MOTOR NYALA (RUNNING)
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
                # Motor MATI: kembali dan bertahan di posisi 90 derajat
                diff = 90.0 - sim_angle
                if abs(diff) > 0.1:
                    step = math.copysign(min(abs(diff), sim_speed * dt * 2.0), diff)
                    sim_angle += step
                else:
                    sim_angle = 90.0

            try:
                ppi_queue.put_nowait({"type": "sweep", "angle": sim_angle})
            except queue.Full:
                pass

            stop_event.wait(0.04)

    print("[servo] Worker servo controller selesai.")
