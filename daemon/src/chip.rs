//! The transceiver model the board carries.
//!
//! The AD9361 and AD9363 are the same silicon family with different guaranteed
//! limits: the AD9363 is an AD9361 with a narrower tuning range and analog
//! bandwidth. The board variant cannot be detected in software, because
//! `REG_PRODUCT_ID` reads the same on every model in the family, so the model
//! is an explicit setting rather than something the daemon probes.
//!
//! The digital interface limits are the same on both models and live in
//! [`crate::radio`]; they follow the board's LVDS wiring, not the RFIC.

use clap::ValueEnum;

/// Narrowest analog filter corner the family accepts.
pub const MIN_BANDWIDTH_HZ: u32 = 200_000;

/// The RFIC fitted to the board.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, ValueEnum)]
pub enum Chip {
    /// 70 MHz to 6 GHz, 56 MHz analog bandwidth.
    #[default]
    #[value(name = "ad9361")]
    Ad9361,
    /// 325 MHz to 3.8 GHz, 20 MHz analog bandwidth.
    #[value(name = "ad9363")]
    Ad9363,
}

impl Chip {
    pub fn as_str(self) -> &'static str {
        match self {
            Chip::Ad9361 => "ad9361",
            Chip::Ad9363 => "ad9363",
        }
    }

    /// Lowest local-oscillator frequency the model guarantees.
    pub fn min_frequency_hz(self) -> u64 {
        match self {
            Chip::Ad9361 => 70_000_000,
            Chip::Ad9363 => 325_000_000,
        }
    }

    /// Highest local-oscillator frequency the model guarantees.
    pub fn max_frequency_hz(self) -> u64 {
        match self {
            Chip::Ad9361 => 6_000_000_000,
            Chip::Ad9363 => 3_800_000_000,
        }
    }

    /// Widest analog filter the model guarantees.
    pub fn max_bandwidth_hz(self) -> u32 {
        match self {
            Chip::Ad9361 => 56_000_000,
            Chip::Ad9363 => 20_000_000,
        }
    }

    /// The model code the shim's `psks_ad9361_init` maps onto the driver's
    /// `enum dev_id`. Kept as a plain number so the C layer owns the enum.
    pub fn dev_sel_code(self) -> u8 {
        match self {
            Chip::Ad9361 => 0,
            Chip::Ad9363 => 1,
        }
    }

    /// Parses the value names of [`Chip`] and the older `--chip` spellings.
    pub fn parse(name: &str) -> Option<Self> {
        match name.trim().to_ascii_lowercase().as_str() {
            "ad9361" => Some(Chip::Ad9361),
            "ad9363" | "ad9363a" => Some(Chip::Ad9363),
            _ => None,
        }
    }
}

impl std::fmt::Display for Chip {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(self.as_str())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn model_limits_match_the_data_sheet() {
        assert_eq!(
            (
                Chip::Ad9361.min_frequency_hz(),
                Chip::Ad9361.max_frequency_hz()
            ),
            (70_000_000, 6_000_000_000)
        );
        assert_eq!(Chip::Ad9361.max_bandwidth_hz(), 56_000_000);
        assert_eq!(
            (
                Chip::Ad9363.min_frequency_hz(),
                Chip::Ad9363.max_frequency_hz()
            ),
            (325_000_000, 3_800_000_000)
        );
        assert_eq!(Chip::Ad9363.max_bandwidth_hz(), 20_000_000);
        assert!(MIN_BANDWIDTH_HZ < Chip::Ad9363.max_bandwidth_hz());
    }

    #[test]
    fn the_default_model_is_the_ad9361_board_this_fork_targets() {
        assert_eq!(Chip::default(), Chip::Ad9361);
    }

    #[test]
    fn model_names_round_trip_and_reject_unknown_ones() {
        assert_eq!(Chip::parse("ad9361"), Some(Chip::Ad9361));
        assert_eq!(Chip::parse("AD9363"), Some(Chip::Ad9363));
        assert_eq!(Chip::parse(" ad9363a "), Some(Chip::Ad9363));
        assert_eq!(Chip::parse("ad9364"), None);
        for chip in [Chip::Ad9361, Chip::Ad9363] {
            assert_eq!(Chip::parse(chip.as_str()), Some(chip));
        }
        assert_ne!(Chip::Ad9361.dev_sel_code(), Chip::Ad9363.dev_sel_code());
    }
}
