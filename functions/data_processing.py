"""Data processing module for RF signal analysis.

This module provides functions for loading, processing, and analyzing RF data
from the ADC, including FFT computation, peak detection, and statistical analysis.
"""

import queue
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
from numpy.typing import NDArray
from scipy.fft import rfft, rfftfreq
from scipy.signal import find_peaks, get_window, savgol_filter

from config import (
    SAMPLE_RATE,
    RADAR_MAX_RANGE,
    FFT_SMOOTHING_ENABLED,
    FFT_SMOOTHING_METHOD,
    FFT_SMOOTHING_WINDOW,
    FFT_SAVGOL_WINDOW,
    FFT_SAVGOL_POLYORDER,
    FFT_MAGNITUDE_MODE,
    FFT_IMPEDANCE_OHMS,
    FFT_MAGNITUDE_FLOOR_DBM,
    TARGET_FREQ_THRESHOLD_KHZ,
    TARGET_FREQ_MAX_KHZ,
    FMCW_RANGE_FACTOR_M_PER_KHZ,
    TARGET_MAG_THRESHOLD_DBM,
    FILTERED_EXTREMA_INDEX_THRESHOLD,
)

# --- Signal Analysis Functions ---

def smooth_spectrum(
    magnitudes: NDArray[np.float64],
    window_size: int = 5,
    method: str = "moving_average",
    savgol_window: int = 51,
    savgol_polyorder: int = 3
) -> NDArray[np.float64]:
    """Apply smoothing filter to reduce noise grass in spectrum.
    
    Args:
        magnitudes: Magnitude array to smooth
        window_size: Moving average window size
        method: Smoothing method ('moving_average' or 'savgol')
        savgol_window: Window length for Savitzky-Golay filter (must be odd)
        savgol_polyorder: Polynomial order for Savitzky-Golay filter
        
    Returns:
        Smoothed magnitude array
    """
    n = len(magnitudes)
    if n == 0:
        return magnitudes

    method = (method or "moving_average").lower()

    if method == "savgol":
        if n < 3:
            return magnitudes

        window = min(savgol_window, n)
        if window % 2 == 0:
            window -= 1

        min_window = max(savgol_polyorder + 1, 3)
        if min_window % 2 == 0:
            min_window += 1

        if window < min_window:
            window = min_window

        if window > n:
            window = n if n % 2 == 1 else n - 1

        if window < 3 or window <= savgol_polyorder:
            return magnitudes

        try:
            return savgol_filter(magnitudes, window_length=window, polyorder=savgol_polyorder)
        except ValueError:
            # Fallback to moving average if parameters invalid
            pass

    if window_size <= 1 or n < window_size:
        return magnitudes

    kernel = np.ones(window_size, dtype=np.float64) / window_size
    smoothed = np.convolve(magnitudes, kernel, mode="same")
    return smoothed


def compute_fft(
    channel: NDArray[np.float32],
    sample_rate: int,
    window: str = "hann",
    smooth: bool = True,
    smooth_window: int = 5,
    impedance_ohms: float = FFT_IMPEDANCE_OHMS
) -> Tuple[NDArray[np.float64], NDArray[np.float64]]:
    """Compute FFT spectrum in calibrated physical RF power (dBm) into 50 ohms load.
    
    Args:
        channel: Input signal data (in Volts or raw 16-bit ADC counts)
        sample_rate: Sample rate in Hz
        window: Window function name (default: 'hann')
        smooth: Apply smoothing to reduce noise (default: True)
        smooth_window: Smoothing window size (default: 5)
        impedance_ohms: RF load impedance in Ohms (default: 50.0)
        
    Returns:
        Tuple of (frequencies_khz, magnitudes_dbm)
    """
    n = len(channel)
    if n == 0:
        return np.array([], dtype=np.float64), np.array([], dtype=np.float64)

    # Convert raw 16-bit ADC counts to physical Volts if not already in Volts
    # (PCI-9846H standard range is +/- 1.0 V full scale across 16-bit counts [-32768, 32767])
    arr = np.asarray(channel, dtype=np.float64)
    if np.max(np.abs(arr)) > 2.0:
        v_signal = arr / 32768.0
    else:
        v_signal = arr

    # Window function with coherent gain normalization
    win_sum = float(n)
    if window:
        try:
            w = get_window(window, n, fftbins=True)
            v_signal = v_signal * w
            win_sum = float(np.sum(w))
        except Exception:
            pass

    if win_sum <= 0:
        win_sum = float(n)

    # Compute single-sided real FFT (positive frequencies only)
    fft_result = rfft(v_signal)
    
    # Peak voltage amplitude for each frequency bin:
    # For positive frequencies (k > 0): V_peak = 2.0 * |X[k]| / sum(w)
    # For DC (k = 0): V_peak = |X[0]| / sum(w)
    v_peak = (2.0 / win_sum) * np.abs(fft_result)
    if len(v_peak) > 0:
        v_peak[0] *= 0.5

    # Power in milliwatts into impedance (default 50 ohms):
    # P_watts = (V_rms)^2 / R = (V_peak / sqrt(2))^2 / R = V_peak^2 / (2 * R)
    # P_mW = P_watts * 1000 = (500 / R) * V_peak^2
    # Into 50 ohms: P_mW = 10 * V_peak^2
    # P_dBm = 10 * log10(P_mW) = 10 + 20 * log10(V_peak)
    scale_factor = 500.0 / max(float(impedance_ohms), 1e-6)
    p_mw = scale_factor * (v_peak ** 2)
    magnitudes_dbm = 10.0 * np.log10(np.maximum(p_mw, 1e-15))

    # Apply smoothing to reduce noise spikes
    if smooth:
        magnitudes_dbm = smooth_spectrum(
            magnitudes_dbm,
            window_size=smooth_window,
            method=FFT_SMOOTHING_METHOD,
            savgol_window=FFT_SAVGOL_WINDOW,
            savgol_polyorder=FFT_SAVGOL_POLYORDER,
        )

    magnitudes_dbm = np.maximum(magnitudes_dbm, FFT_MAGNITUDE_FLOOR_DBM)

    frequencies_khz = rfftfreq(n, d=1.0 / sample_rate) / 1000.0
    return frequencies_khz, magnitudes_dbm


def compute_fft_linear(
    channel: NDArray[np.float32],
    sample_rate: int
) -> Tuple[NDArray[np.float64], NDArray[np.float64]]:
    """Compute FFT spectrum magnitude in linear scale (no log, no smoothing).

    Args:
        channel: Input signal data
        sample_rate: Sample rate in Hz

    Returns:
        Tuple of (frequencies_khz, magnitudes_linear)
    """
    n = len(channel)
    if n == 0:
        return np.array([], dtype=np.float64), np.array([], dtype=np.float64)

    x = np.asarray(channel, dtype=np.float64)
    fft_result = rfft(x)
    magnitudes = np.abs(fft_result)
    frequencies_khz = rfftfreq(n, d=1.0 / sample_rate) / 1000.0

    return (
        np.ascontiguousarray(frequencies_khz, dtype=np.float64),
        np.ascontiguousarray(magnitudes, dtype=np.float64),
    )

def find_peak_metrics(
    frequencies: NDArray[np.float64],
    magnitudes: NDArray[np.float64],
    freq_min_khz: float = 0.0,
) -> Tuple[float, float]:
    """Find peak frequency and magnitude from FFT data.

    Bins below ``freq_min_khz`` are skipped: the first bins after DC carry
    residual offset, 1/f noise and Tx->Rx leakage, not targets.

    Args:
        frequencies: Frequency array in kHz
        magnitudes: Magnitude array in dBm
        freq_min_khz: Low-frequency noise guard in kHz (default: 0, whole spectrum)

    Returns:
        Tuple of (peak_frequency, peak_magnitude_dbm)
    """
    if len(magnitudes) == 0:
        return 0.0, 0.0

    valid = np.flatnonzero(np.asarray(frequencies) >= freq_min_khz)
    if len(valid) == 0:
        return 0.0, 0.0

    peak_index = valid[np.argmax(np.asarray(magnitudes)[valid])]
    peak_freq = float(frequencies[peak_index])
    peak_mag = float(magnitudes[peak_index])
    
    return peak_freq, peak_mag

def find_top_extrema(
    frequencies: NDArray[np.float64],
    magnitudes: NDArray[np.float64],
    n_extrema: int = 3,
    prominence_db: float = 3.0,
    distance_bins: int = 1
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Find top peaks and valleys in the spectrum.
    
    Args:
        frequencies: Frequency array in kHz from compute_fft
        magnitudes: Magnitude array in dBm from compute_fft
        n_extrema: Number of top peaks/valleys to extract
        prominence_db: Prominence threshold for peak detection in dB
        distance_bins: Minimum distance between peaks in FFT bins
        
    Returns:
        Tuple of (peaks, valleys) where each is a list of dicts with
        keys: 'index', 'freq_khz', 'mag_db'
    """
    if len(magnitudes) == 0:
        return [], []

    # Find peaks in magnitude spectrum
    peak_idx, _ = find_peaks(
        magnitudes,
        prominence=prominence_db,
        distance=distance_bins
    )
    
    # Sort peaks by magnitude (highest first)
    peak_idx_sorted = sorted(
        peak_idx,
        key=lambda i: magnitudes[i],
        reverse=True
    )[:n_extrema]
    
    peaks = [
        {
            "index": int(i),
            "freq_khz": float(frequencies[i]),
            "mag_db": float(magnitudes[i])
        }
        for i in peak_idx_sorted
    ]

    return peaks, []


def find_target_extrema(
    frequencies: NDArray[np.float64],
    magnitudes: NDArray[np.float64],
    freq_min_khz: float = TARGET_FREQ_THRESHOLD_KHZ,
    freq_max_khz: float = TARGET_FREQ_MAX_KHZ,
    n_extrema: int = 5,
    prominence_db: float = 3.0,
    distance_bins: int = 1
) -> Tuple[List[Dict[str, Any]], float, float]:
    """Find top peaks within the FMCW radar Rx beat frequency passband [30 kHz - 5000 kHz].
    
    This function filters the spectrum to consider only frequencies within the
    radar operational FMCW receiver specification (30 kHz = 90 m to 5000 kHz = 15 km).
    
    Args:
        frequencies: Frequency array in kHz from compute_fft
        magnitudes: Magnitude array in dBm from compute_fft
        freq_min_khz: Minimum beat frequency in kHz (default: 30.0 kHz)
        freq_max_khz: Maximum beat frequency in kHz (default: 5000.0 kHz = 5 MHz)
        n_extrema: Number of top peaks to extract
        prominence_db: Prominence threshold for peak detection in dB
        distance_bins: Minimum distance between peaks in FFT bins
        
    Returns:
        Tuple of (peaks, highest_peak_freq, highest_peak_mag) where:
        - peaks: List of dicts with keys 'index', 'freq_khz', 'range_km', 'mag_db'
        - highest_peak_freq: Frequency of highest peak in kHz
        - highest_peak_mag: Magnitude of highest peak in dBm
    """
    if len(magnitudes) == 0:
        return [], 0.0, 0.0
    
    # Filter frequencies within FMCW target beat band [30 kHz, 5000 kHz]
    freq_mask = (frequencies >= freq_min_khz) & (frequencies <= freq_max_khz)
    
    if not np.any(freq_mask):
        return [], 0.0, 0.0
    
    # Get filtered data
    filtered_freqs = frequencies[freq_mask]
    filtered_mags = magnitudes[freq_mask]
    filtered_indices = np.where(freq_mask)[0]
    
    # Find peaks in filtered spectrum
    peak_idx, _ = find_peaks(
        filtered_mags,
        prominence=prominence_db,
        distance=distance_bins
    )
    
    if len(peak_idx) == 0:
        # No distinct peak found with prominence, return highest point
        max_idx = np.argmax(filtered_mags)
        if max_idx == 0 and len(filtered_mags) > 1:
            # Highest point is the lower band edge: that is the falling skirt of
            # the near-DC noise lobe, not a target echo.
            return [], 0.0, 0.0
        highest_freq = float(filtered_freqs[max_idx])
        highest_mag = float(filtered_mags[max_idx])
        highest_range = float((highest_freq * 3.0) / 1000.0)
        
        return [
            {
                "index": int(filtered_indices[max_idx]),
                "freq_khz": highest_freq,
                "range_km": highest_range,
                "mag_db": highest_mag
            }
        ], highest_freq, highest_mag
    
    # Sort peaks by magnitude (highest first)
    peak_idx_sorted = sorted(
        peak_idx,
        key=lambda i: filtered_mags[i],
        reverse=True
    )[:n_extrema]
    
    # Build peak list with FMCW physical range
    peaks = [
        {
            "index": int(filtered_indices[i]),
            "freq_khz": float(filtered_freqs[i]),
            "range_km": float((filtered_freqs[i] * 3.0) / 1000.0),
            "mag_db": float(filtered_mags[i])
        }
        for i in peak_idx_sorted
    ]
    
    # Get highest peak
    highest_peak = peaks[0] if peaks else {"freq_khz": 0.0, "mag_db": 0.0}
    highest_freq = highest_peak["freq_khz"]
    highest_mag = highest_peak["mag_db"]
    
    return peaks, highest_freq, highest_mag


def find_filtered_extrema(
    frequencies: NDArray[np.float64],
    magnitudes: NDArray[np.float64],
    index_threshold: int = FILTERED_EXTREMA_INDEX_THRESHOLD,
    index_max: int = 10_000,
    n_extrema: int = 5,
    prominence_db: float = 3.0,
    distance_bins: int = 1
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Find top peaks and valleys within FFT bin index range up to Nyquist limit (10 MHz).
    
    This function analyzes spectrum features between index_threshold (default: 30 bins = 30 kHz)
    and index_max (default: 10,000 bins = 10 MHz Nyquist limit @ 20 MS/s).
    
    Args:
        frequencies: Frequency array in kHz from compute_fft
        magnitudes: Magnitude array in dBm from compute_fft
        index_threshold: Minimum FFT bin index to consider (default: 30 bins = 30 kHz)
        index_max: Maximum FFT bin index to consider (default: 10,000 bins = 10 MHz Nyquist)
        n_extrema: Number of top peaks/valleys to extract
        prominence_db: Prominence threshold for peak detection in dB
        distance_bins: Minimum distance between peaks in FFT bins
        
    Returns:
        Tuple of (peaks, valleys) where each is a list of dicts with
        keys: 'index', 'freq_khz', 'range_km', 'mag_db'
    """
    if len(magnitudes) == 0:
        return [], []
    
    max_idx = min(len(magnitudes), index_max)
    if index_threshold >= max_idx:
        return [], []
    
    # Get filtered data within [index_threshold, max_idx]
    filtered_freqs = frequencies[index_threshold:max_idx]
    filtered_mags = magnitudes[index_threshold:max_idx]
    
    if len(filtered_mags) == 0:
        return [], []
    
    # Find peaks in filtered spectrum
    peak_idx, _ = find_peaks(
        filtered_mags,
        prominence=prominence_db,
        distance=distance_bins
    )
    
    # Sort peaks by magnitude (highest first)
    peak_idx_sorted = sorted(
        peak_idx,
        key=lambda i: filtered_mags[i],
        reverse=True
    )[:n_extrema]
    
    # Build peak list with original indices
    peaks = [
        {
            "index": int(i + index_threshold),
            "freq_khz": float(filtered_freqs[i]),
            "range_km": float((filtered_freqs[i] * 3.0) / 1000.0),
            "mag_db": float(filtered_mags[i])
        }
        for i in peak_idx_sorted
    ]
    
    return peaks, []

# --- Signal Processing Helpers ---

def process_raw_channels(
    ch1_data: NDArray[np.float32],
    ch2_data: NDArray[np.float32],
    sample_rate: int,
    *,
    smooth: Optional[bool] = None,
    freq_min_khz: Optional[float] = None,
    freq_max_khz: Optional[float] = None,
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Process in-memory channel arrays, compute FFT, and return results.
    
    Args:
        ch1_data: Channel 1 signal array (CH0 or CH1)
        ch2_data: Channel 2 signal array (CH2 or CH3)
        sample_rate: Sample rate in Hz
        smooth: Optional override for FFT smoothing enabled flag
        freq_min_khz: Optional override for minimum target beat frequency (kHz)
        freq_max_khz: Optional override for maximum target beat frequency (kHz)
        
    Returns:
        Tuple of (fft_result, metrics)
    """
    if ch1_data is None or len(ch1_data) == 0:
        return None, None

    use_smooth = FFT_SMOOTHING_ENABLED if smooth is None else bool(smooth)
    min_khz = TARGET_FREQ_THRESHOLD_KHZ if freq_min_khz is None else float(freq_min_khz)
    max_khz = TARGET_FREQ_MAX_KHZ if freq_max_khz is None else float(freq_max_khz)

    # Remove DC offset to obtain clean AC RF signals
    ch1_ac = ch1_data - np.mean(ch1_data)
    ch2_ac = ch2_data - np.mean(ch2_data)

    n_samples = len(ch1_ac)

    # Compute FFT with smoothing configuration
    freqs_ch1, mag_ch1 = compute_fft(
        ch1_ac, sample_rate,
        smooth=use_smooth,
        smooth_window=FFT_SMOOTHING_WINDOW
    )
    freqs_ch2, mag_ch2 = compute_fft(
        ch2_ac, sample_rate,
        smooth=use_smooth,
        smooth_window=FFT_SMOOTHING_WINDOW
    )

    display_mag_ch1, display_mag_ch2 = mag_ch1, mag_ch2
    if FFT_MAGNITUDE_MODE.lower() == "linear":
        _, display_mag_ch1 = compute_fft_linear(ch1_ac, sample_rate)
        _, display_mag_ch2 = compute_fft_linear(ch2_ac, sample_rate)

    # Spectrum peak readout ignores the near-DC noise below the min beat frequency
    peak_freq_ch1, peak_mag_ch1 = find_peak_metrics(freqs_ch1, mag_ch1, freq_min_khz=min_khz)
    peak_freq_ch2, peak_mag_ch2 = find_peak_metrics(freqs_ch2, mag_ch2, freq_min_khz=min_khz)

    # Extract target peaks within configured FMCW beat band
    ch1_target_peaks, target_freq_ch1, target_mag_ch1 = find_target_extrema(
        freqs_ch1, mag_ch1,
        freq_min_khz=min_khz,
        freq_max_khz=max_khz,
        n_extrema=5
    )
    ch2_target_peaks, target_freq_ch2, target_mag_ch2 = find_target_extrema(
        freqs_ch2, mag_ch2,
        freq_min_khz=min_khz,
        freq_max_khz=max_khz,
        n_extrema=5
    )

    # Extract top peaks with bin indices across full spectrum (up to Nyquist 10 MHz)
    ch1_peaks, _ = find_top_extrema(
        freqs_ch1, mag_ch1,
        n_extrema=5,
        prominence_db=3.0,
        distance_bins=1
    )
    ch2_peaks, _ = find_top_extrema(
        freqs_ch2, mag_ch2,
        n_extrema=5,
        prominence_db=3.0,
        distance_bins=1
    )
    
    # Extract filtered peaks (from min_khz bin up to Nyquist index 10,000 @ 20 MS/s)
    idx_thresh = (
        FILTERED_EXTREMA_INDEX_THRESHOLD
        if freq_min_khz is None
        else max(1, int(round(min_khz)))
    )
    ch1_filtered_peaks, _ = find_filtered_extrema(
        freqs_ch1, mag_ch1,
        index_threshold=idx_thresh,
        index_max=10_000,
        n_extrema=5,
        prominence_db=3.0,
        distance_bins=1
    )
    ch2_filtered_peaks, _ = find_filtered_extrema(
        freqs_ch2, mag_ch2,
        index_threshold=idx_thresh,
        index_max=10_000,
        n_extrema=5,
        prominence_db=3.0,
        distance_bins=1
    )

    fft_result = {
        "status": "done",
        "freqs_ch1": freqs_ch1,
        "mag_ch1": display_mag_ch1,
        "freqs_ch2": freqs_ch2,
        "mag_ch2": display_mag_ch2,
        "n_samples": n_samples,
        "sample_rate": sample_rate,
        "metrics": {
            "ch1": {
                "peak_freq": peak_freq_ch1,
                "peak_mag": peak_mag_ch1,
                "target_freq": target_freq_ch1,
                "target_mag": target_mag_ch1,
                "target_peaks": ch1_target_peaks,
                "peaks": ch1_peaks,
                "filtered_peaks": ch1_filtered_peaks,
            },
            "ch2": {
                "peak_freq": peak_freq_ch2,
                "peak_mag": peak_mag_ch2,
                "target_freq": target_freq_ch2,
                "target_mag": target_mag_ch2,
                "target_peaks": ch2_target_peaks,
                "peaks": ch2_peaks,
                "filtered_peaks": ch2_filtered_peaks,
            }
        }
    }
    return fft_result, fft_result["metrics"]



def calculate_target_distance(
    metrics: Optional[Dict[str, Any]],
    *,
    mag_threshold_db: float = TARGET_MAG_THRESHOLD_DBM,
    freq_min_khz: float = TARGET_FREQ_THRESHOLD_KHZ,
    freq_max_khz: float = TARGET_FREQ_MAX_KHZ,
    channel_mode: str = "auto",
    max_range: float = RADAR_MAX_RANGE,
) -> Optional[float]:
    """Estimate target distance in kilometers using the strongest qualifying FMCW beat peak.

    Berdasarkan persamaan FMCW Radar:
        R (m) = f_b (kHz) * 3.0 m
        R (km) = (f_b * 3.0) / 1000.0
    Rentang beat Rx 30 kHz (90 m) s.d. 7000 kHz (21 km, batas atas band-pass filter).
    Target di luar ``max_range`` diabaikan (None), tidak di-clamp ke tepi layar.

    Args:
        metrics: Dictionary containing channel metrics from :func:`process_raw_channels`.
        mag_threshold_db: Minimum magnitude (dBm) required for a valid target peak.
        freq_min_khz: Minimum beat frequency in kHz (default: 30.0 kHz = 90 m).
        freq_max_khz: Maximum beat frequency in kHz (default: 7000.0 kHz = 21 km, BPF limit).
        channel_mode: One of "auto", "ch1", or "ch2".
        max_range: Maximum radar range in kilometers (default: 21.0 km). Targets beyond
            this range return None instead of being clamped.

    Returns:
        Estimated distance in kilometers, or None if no qualifying target peak is found.
    """
    if not metrics:
        return None

    best_candidate: Optional[Tuple[float, float]] = None  # (mag_db, freq_khz)

    channel_mode_normalized = channel_mode.lower()
    if channel_mode_normalized == "ch1":
        channel_order = ("ch1",)
    elif channel_mode_normalized == "ch2":
        channel_order = ("ch2",)
    else:
        channel_order = ("ch1", "ch2")

    for channel_key in channel_order:
        channel_metrics = metrics.get(channel_key)
        if not channel_metrics:
            continue

        for peak_list_key in ("target_peaks", "filtered_peaks", "peaks"):
            for peak in channel_metrics.get(peak_list_key, []):
                peak_mag = peak.get("mag_db")
                peak_freq = peak.get("freq_khz")

                if peak_mag is None or peak_freq is None:
                    continue
                if peak_mag < mag_threshold_db:
                    continue
                if not (freq_min_khz <= peak_freq <= freq_max_khz):
                    continue

                if best_candidate is None or peak_mag > best_candidate[0]:
                    best_candidate = (float(peak_mag), float(peak_freq))

    if not best_candidate:
        return None

    _, best_freq = best_candidate
    distance_km = (best_freq * FMCW_RANGE_FACTOR_M_PER_KHZ) / 1000.0

    if distance_km <= 0 or distance_km > max_range:
        return None

    return float(distance_km)



# --- Worker Thread Functions --- #

def angle_worker(ppi_queue: queue.Queue, stop_event: threading.Event) -> None:
    """Antenna beam sweep worker driven by KYDAS4801A servo controller.
    
    Communicates via serial RS232 with the KYDAS4801A driver, controls back-and-forth
    sweep motion between 0 and 180 degrees, and streams calibrated angles to the PPI queue.
    If the hardware is not connected, gracefully falls back to smooth simulated sweeping.
    
    Args:
        ppi_queue: Queue for sending angle updates to PPI display
        stop_event: Event to signal worker shutdown
    """
    try:
        from app.servo_controller import run_servo_angle_worker
        run_servo_angle_worker(ppi_queue, stop_event)
    except Exception as e:
        print(f"[servo] Exception dalam servo angle worker: {e}")
        stop_event.wait(2.0)


def fft_data_worker(
    fft_queue: queue.Queue,
    ppi_queue: queue.Queue,
    stop_event: threading.Event,
    raw_data_queue: Optional[queue.Queue] = None
) -> None:
    """Compute FFT & metrics from in-memory queue or fallback file monitoring.
    
    Args:
        fft_queue: Queue for FFT results
        ppi_queue: Queue for PPI/target data
        stop_event: Event to signal worker shutdown
        raw_data_queue: Optional in-memory raw acquisition queue
    """
    sr: int = SAMPLE_RATE
    from app import settings

    while not stop_event.is_set():
        try:
            # Pure in-memory streaming from C DAQ engine
            if raw_data_queue is not None:
                try:
                    event = raw_data_queue.get(timeout=0.05)
                    ch1_data = event["ch1"]
                    ch2_data = event["ch2"]
                    evt_sr = event.get("sample_rate", sr)

                    threshold_dbm = float(settings.get("detection.threshold_dbm"))
                    min_freq_khz = float(settings.get("detection.min_freq_khz"))
                    max_freq_khz = float(settings.get("detection.max_freq_khz"))
                    max_range_km = float(settings.get("ppi.max_range_km"))
                    smooth_enabled = bool(settings.get("fft.smoothing"))

                    fft_result, metrics = process_raw_channels(
                        ch1_data,
                        ch2_data,
                        evt_sr,
                        smooth=smooth_enabled,
                        freq_min_khz=min_freq_khz,
                        freq_max_khz=max_freq_khz,
                    )
                    if fft_result:
                        if fft_queue.full():
                            try:
                                fft_queue.get_nowait()
                            except queue.Empty:
                                pass
                        fft_queue.put_nowait(fft_result)
                        distance = calculate_target_distance(
                            metrics,
                            mag_threshold_db=threshold_dbm,
                            freq_min_khz=min_freq_khz,
                            freq_max_khz=max_freq_khz,
                            max_range=max_range_km,
                        )
                        if distance:
                            if ppi_queue.full():
                                try:
                                    ppi_queue.get_nowait()
                                except queue.Empty:
                                    pass
                            ppi_queue.put_nowait({"type": "target", "distance": distance})
                except queue.Empty:
                    pass
            else:
                time.sleep(0.05)

        except Exception as e:
            print(f"Error in fft_data_worker: {e}")
            time.sleep(0.05)


def sinewave_data_worker(
    result_queue: queue.Queue,
    stop_event: threading.Event,
    raw_data_queue: Optional[queue.Queue] = None
) -> None:
    """Provide waveform data for sinewave plot directly from in-memory queue.
    
    Args:
        result_queue: Queue for sinewave data
        stop_event: Event to signal worker shutdown
        raw_data_queue: Optional in-memory raw acquisition queue
    """
    sr: int = SAMPLE_RATE

    while not stop_event.is_set():
        try:
            # Pure in-memory streaming from C DAQ engine
            if raw_data_queue is not None:
                try:
                    event = raw_data_queue.get(timeout=0.05)
                    ch1_data = event["ch1"]
                    ch2_data = event["ch2"]
                    evt_sr = event.get("sample_rate", sr)
                    n_samples = len(ch1_data)

                    # Subtract DC offset so waveform centers cleanly on 0
                    ch1_centered = ch1_data - np.mean(ch1_data)
                    ch2_centered = ch2_data - np.mean(ch2_data)

                    time_axis_us = np.linspace(
                        0, n_samples / evt_sr, n_samples, endpoint=False
                    ) * 1e6

                    result_data = {
                        "status": "done",
                        "time_axis": time_axis_us,
                        "ch1_data": ch1_centered,
                        "ch2_data": ch2_centered,
                        "n_samples": n_samples
                    }
                    if result_queue.full():
                        try:
                            result_queue.get_nowait()
                        except queue.Empty:
                            pass
                    result_queue.put_nowait(result_data)
                except queue.Empty:
                    pass
            else:
                time.sleep(0.05)

        except Exception as e:
            print(f"Error in sinewave_data_worker: {e}")
            time.sleep(0.05)
