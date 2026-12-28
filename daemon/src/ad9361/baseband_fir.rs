//! AD9361-family programmable FIR design.
//!
//! 127 taps plus a trailing zero keep the group delay at 63 samples whatever
//! the cutoff, which the delay compensation depends on.

use crate::rate_filter::bessel_i0;

pub const TAPS: usize = 128;
const DESIGN_TAPS: usize = TAPS - 1;
/// Fraction of the sample rate.
const PASSBAND_EDGE_MAX: f64 = 0.42;
const STOPBAND_DB: f64 = 80.0;
const Q15_ONE: f64 = 32768.0;
const COEF_MAX: f64 = 32767.0;

fn kaiser_beta() -> f64 {
    0.1102 * (STOPBAND_DB - 8.7)
}

/// Fraction of the filter's high-rate side.
fn transition_width() -> f64 {
    (STOPBAND_DB - 7.95) / (2.285 * 2.0 * std::f64::consts::PI * (DESIGN_TAPS - 1) as f64)
}

/// Fractions of the sample rate.
pub fn band_edges(factor: u32, sample_rate_hz: u32, bandwidth_hz: u32) -> (f64, f64) {
    let half_bandwidth = f64::from(bandwidth_hz) / 2.0 / f64::from(sample_rate_hz);
    let passband = half_bandwidth.min(PASSBAND_EDGE_MAX);
    (passband, passband + transition_width() * f64::from(factor))
}

/// `sample_rate_hz` is the low-rate side.
pub fn design(factor: u32, sample_rate_hz: u32, bandwidth_hz: u32) -> [i16; TAPS] {
    let (passband, stopband) = band_edges(factor, sample_rate_hz, bandwidth_hz);
    let cutoff = (passband + stopband) / 2.0 / f64::from(factor);
    let center = (DESIGN_TAPS - 1) as f64 / 2.0;
    let beta = kaiser_beta();
    let window_norm = bessel_i0(beta);
    let mut h: Vec<f64> = (0..DESIGN_TAPS)
        .map(|n| {
            let offset = n as f64 - center;
            let x = 2.0 * cutoff * offset;
            let sinc = if x == 0.0 {
                1.0
            } else {
                (std::f64::consts::PI * x).sin() / (std::f64::consts::PI * x)
            };
            let edge = offset / center;
            sinc * bessel_i0(beta * (1.0 - edge * edge).max(0.0).sqrt()) / window_norm
        })
        .collect();
    let sum: f64 = h.iter().sum();
    let mut scale = Q15_ONE * f64::from(factor) / sum;
    let peak = h.iter().fold(0.0f64, |peak, tap| peak.max(tap.abs())) * scale;
    if peak > COEF_MAX {
        scale *= COEF_MAX / peak;
    }
    for tap in &mut h {
        *tap *= scale;
    }
    let mut coef = [0i16; TAPS];
    for (slot, tap) in coef.iter_mut().zip(h) {
        *slot = tap.round() as i16;
    }
    coef
}

#[cfg(test)]
mod tests {
    use super::*;

    /// `freq` is a fraction of the high-rate side.
    fn gain_db(coef: &[i16], freq: f64) -> f64 {
        let (mut re, mut im) = (0.0, 0.0);
        for (n, tap) in coef.iter().enumerate() {
            let phase = -2.0 * std::f64::consts::PI * freq * n as f64;
            re += f64::from(*tap) * phase.cos();
            im += f64::from(*tap) * phase.sin();
        }
        let dc: f64 = coef.iter().map(|&tap| f64::from(tap)).sum();
        20.0 * ((re * re + im * im).sqrt() / dc).log10()
    }

    fn response(factor: u32, rate: u32, bandwidth: u32) -> (f64, f64) {
        let coef = design(factor, rate, bandwidth);
        let (passband, stopband) = band_edges(factor, rate, bandwidth);
        let steps = 2000;
        let mut ripple = 0.0f64;
        let mut stop = f64::NEG_INFINITY;
        for i in 0..=steps {
            let at_rate = 0.5 * f64::from(factor) * i as f64 / steps as f64;
            let db = gain_db(&coef, at_rate / f64::from(factor));
            if at_rate <= passband {
                ripple = ripple.max(db.abs());
            } else if at_rate >= stopband {
                stop = stop.max(db);
            }
        }
        (ripple, stop)
    }

    #[test]
    fn the_filter_is_symmetric_with_a_trailing_zero_so_its_delay_is_63_taps() {
        for (factor, bandwidth) in [(2, 18_000_000), (4, 200_000), (2, 1_000_000)] {
            let coef = design(factor, 2_000_000, bandwidth);
            assert_eq!(coef[TAPS - 1], 0);
            for n in 0..DESIGN_TAPS {
                assert_eq!(coef[n], coef[DESIGN_TAPS - 1 - n]);
            }
        }
    }

    #[test]
    fn the_dc_gain_is_the_ratio_in_q15() {
        for factor in [2, 4] {
            for bandwidth in [200_000, 1_250_000, 18_000_000] {
                let coef = design(factor, 4_915_200, bandwidth);
                let sum: i32 = coef.iter().map(|&tap| i32::from(tap)).sum();
                let expected = Q15_ONE as i32 * factor as i32;
                assert!(
                    (sum - expected).abs() <= expected / 50,
                    "x{factor} at {bandwidth} Hz sums to {sum}"
                );
            }
        }
    }

    #[test]
    fn a_bandwidth_wider_than_the_rate_keeps_the_anti_alias_edges() {
        for factor in [2, 4] {
            let (passband, stopband) = band_edges(factor, 14_000_000, 18_000_000);
            assert_eq!(passband, PASSBAND_EDGE_MAX);
            assert!(stopband <= 0.58, "x{factor} stopband at {stopband}");
            let (ripple, stop) = response(factor, 14_000_000, 18_000_000);
            assert!(ripple < 0.01, "x{factor} passband ripple {ripple} dB");
            assert!(stop < -75.0, "x{factor} stopband {stop} dB");
        }
    }

    #[test]
    fn the_passband_follows_a_narrower_bandwidth() {
        let (passband, _) = band_edges(2, 14_000_000, 5_000_000);
        assert!((passband - 2.5e6 / 14e6).abs() < 1e-12);
        let (ripple, stop) = response(2, 14_000_000, 5_000_000);
        assert!(ripple < 0.01, "passband ripple {ripple} dB");
        assert!(stop < -75.0, "stopband {stop} dB");
    }
}
