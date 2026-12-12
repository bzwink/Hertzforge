//! `RandomService` - the Path-B run orchestration + the level ladder state machine.
//!
//! The service owns a [`crate::control::ControlLaw`] (built by a [`law::LawFactory`]; by
//! default the shipped [`crate::control::HinvLaw`]),
//! a persistent Sim [`engine::PlantLoop`], the protection engines, the capture sink,
//! and the [`report::EventLog`]. It runs the state machine
//! (`Idle -> Feasibility -> SysId -> CoherenceGate -> Engaged -> FullLevel -> Stopped`,
//! plus `Aborted` from any running state) and assembles the serde-serializable
//! [`report::ReportData`] + the live [`report::Status`] surface.
//!
//! # The level/schedule split (documented precisely)
//!
//! Two things scale the drive, and they live in DIFFERENT places:
//!
//! - **The SERVICE owns the SCHEDULE level** (the feedforward scale). At schedule level
//!   `L` dB the service commands the law to synthesize at `10^(L/20)` of the full shaped
//!   target: it sets the law's servo target to `full_target_rms * 10^(L/20)` and its
//!   feedforward scale to match. This is the ladder rung (sysID -> -12 -> ... -> 0 dB).
//! - **The LAW owns the TRIM/SERVO around that level** (the law's contract): the scalar
//!   servo holds the realized in-band RMS on the *scheduled* target, and the
//!   mean-preserving per-bin trim flattens the shape. The service NEVER reaches inside
//!   the servo state; it only re-targets it when the schedule advances a rung.
//!
//! So: the schedule sets WHERE the loop aims (the rung), the law's servo + trim drive
//! the measured response to that rung and hold the shape. This is the clean seam that
//! keeps the ladder (service) from fighting the servo (law).
//!
//! # Loop tick (the closed-loop step)
//!
//! One `loop_tick`: synthesize the drive from the law's current PSD via COLA, apply the
//! notch ceiling (notch seam, AFTER synthesis), run one plant segment, measure each control
//! channel's PSD (Welch), composite them (weights/mode), build [`crate::control::LoopInputs`]
//! (with the band + the previous loop's notch mask), call `law.iterate`, then run every
//! protection engine (envelope alarm/abort, kinematic tri-field abort, drive-Vrms
//! clamp+abort, divergence abort, overload proxy).
//!
//! # The law proposes, the core disposes
//!
//! Every law call (the seed, each loop, each commanded level change) is guarded the
//! same way, whichever law the factory built:
//!
//! - **Containment and time.** The call runs under `catch_unwind` and is timed on an
//!   injectable [`law::LawClock`] against `law_guards.budget_fraction` of the
//!   loop's acquisition time (its segment). A panic, an error the law returns, or a
//!   late answer is a MISS. The factory is given the same budget
//!   ([`law::LawSetup::call_budget_s`]), so a law run contained (a law file) is
//!   stopped by its host at that budget; what its host reports (a trap, the
//!   budget, the memory cap, a refused output) is recorded under the reason the
//!   core gives the same failure in a native law, plus `over_memory` and
//!   `bad_diagnostics`, which only a contained law can come to.
//! - **Output checks.** A drive of the wrong length, any non-finite or negative
//!   line, or a non-finite level is a MISS. Lines outside the band are zeroed.
//! - **On a miss** the output is not used: the drive in force is held (carried to
//!   any commanded level by the core itself), the miss is logged and counted, and
//!   a usable call resets the count. At `law_guards.max_misses` in a row the run
//!   records [`report::TripKind::LawFault`] and takes the same ramped controlled
//!   stop as an operator stop (the drive in force is sound, so it is not an
//!   abort). The law is not called again.
//! - **Per-loop change cap.** No in-band line of a usable drive may move more than
//!   [`config::RandomTestConfig::law_change_cap_db`] from the drive in force. A
//!   commanded level change first carries the drive in force to the new level, so
//!   a commanded step is never clamped.
//! - **The core's own divergence.** A line the cap holds back `hinv.divergence_n`
//!   loops running is divergent whatever the law reports; the divergence abort
//!   judges the UNION of those lines and the law's own `divergent_bins`.

pub mod config;
pub mod engine;
pub mod guard;
pub mod law;
pub mod ramp;
pub mod report;
mod trust;

use crate::control::{
    composite_psd, CompositeMode, ControlLaw, LevelCommand, LoopInputs, LoopOutputs, NotchReport,
    NotchSet,
};
use config::{CaptureTrigger, ConfigError, RandomTestConfig, RunMode};
use engine::{DriveSynth, KinematicMonitor, KinematicTrip, LoopConfig, PlantLoop};
use guard::{guarded_call, Budget, Miss};
use hertzforge_breakpoints::{Envelope, LineSpectrum};
use hertzforge_capture::{
    default_data_root, save_snapshot, CaptureConfig, CaptureSink, Mark, Snapshot,
};
use hertzforge_channel_table::{ChannelRole, ChannelTable, Units};
use hertzforge_shaker_db::{FeasibilityCalculator, FeasibilityReport};
use law::{LawClock, LawFactory, LawSetup};
use ramp::DriveRamp;
use report::{
    ChannelRow, CompositeModeRecord, EventKind, EventLog, FeasibilityDigest, Honesty,
    LawFaultReason, LevelHistoryEntry, LimitProfileRow, ReportData, RunSettings, RunState, Status,
    TripKind, TripRecord,
};
use serde::{Deserialize, Serialize};
use std::path::PathBuf;
use std::sync::Arc;

/// The mode payload for a periodic-save [`Snapshot`] (the report spectra).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct RandomSnapshotPayload {
    pub composite_psd: Vec<f64>,
    pub per_channel_psds: Vec<Vec<f64>>,
    pub drive_psd: Vec<f64>,
    pub level_db: f64,
    pub h_mag2: Vec<f64>,
    pub coherence: Vec<f64>,
    /// Notch active-line count at the snapshot.
    pub notch_lines: usize,
    /// Envelope alarm/abort line counts at the snapshot.
    pub alarm_lines: usize,
    pub abort_lines: usize,
    /// df of the line grid (Hz), so the snapshot is self-describing.
    pub df_hz: f64,
}

/// Errors from a service operation.
#[derive(Debug, Clone, PartialEq)]
pub enum ServiceError {
    /// The config was invalid.
    Config(ConfigError),
    /// The operation is not allowed in the current state.
    BadState(String),
    /// The plant/backend refused an operation.
    Plant(String),
    /// A capture/snapshot IO error.
    Io(String),
    /// The referenced system identification could not bring the control
    /// response to its level (`RandomTestConfig::pretest_reference_db`) within
    /// its drive ceiling, or the response did not settle onto it. Nothing was
    /// driven above the ceiling; the run never reached test level.
    SysIdLevelUnreachable {
        /// The identification level asked for, dB relative to the reference.
        level_db: f64,
        /// The control response's in-band rms the level asks for (EU).
        target_rms: f64,
        /// The in-band rms of the control response correlated with the drive at
        /// the last drive tried (EU): the reading the level is judged on.
        reached_rms: f64,
        /// The in-band rms of the control response the drive did not explain at
        /// the last drive tried (EU): the noise the step saw.
        noise_rms: f64,
        /// The last drive tried, V rms.
        drive_vrms: f64,
        /// The identification's drive ceiling, V rms.
        ceiling_vrms: f64,
        /// Drives tried.
        probes: usize,
    },
}

impl std::fmt::Display for ServiceError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            ServiceError::Config(e) => write!(f, "{e}"),
            ServiceError::BadState(s) => write!(f, "bad state: {s}"),
            ServiceError::Plant(s) => write!(f, "plant error: {s}"),
            ServiceError::Io(s) => write!(f, "io error: {s}"),
            ServiceError::SysIdLevelUnreachable {
                level_db,
                target_rms,
                reached_rms,
                noise_rms,
                drive_vrms,
                ceiling_vrms,
                probes,
            } => {
                let below = -level_db;
                if *drive_vrms >= *ceiling_vrms * (1.0 - 1e-9) && reached_rms < target_rms {
                    write!(
                        f,
                        "system identification could not reach its level: at the {} rms drive \
                         ceiling the control response correlated with the drive was {} rms, \
                         short of the {} rms that {below:.1} dB below the reference asks for, \
                         with {} rms of noise the drive does not explain",
                        vrms_words(*ceiling_vrms),
                        sig3(*reached_rms),
                        sig3(*target_rms),
                        sig3(*noise_rms)
                    )
                } else {
                    write!(
                        f,
                        "system identification did not settle on its level: after {probes} \
                         drives the control response correlated with the drive was {} rms at \
                         {} rms, against the {} rms that {below:.1} dB below the reference asks \
                         for, with {} rms of noise the drive does not explain",
                        sig3(*reached_rms),
                        vrms_words(*drive_vrms),
                        sig3(*target_rms),
                        sig3(*noise_rms)
                    )
                }
            }
        }
    }
}

impl std::error::Error for ServiceError {}

impl From<ConfigError> for ServiceError {
    fn from(e: ConfigError) -> Self {
        ServiceError::Config(e)
    }
}

/// Per-channel overload proxy latch.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
struct OverloadLatch {
    channel_index: u32,
    range_max: f64,
    latched: bool,
}

/// One requested FRF pair, in service terms.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct FrfPairReq {
    /// `None` = the synthesized DRIVE is the reference (needs the sysID lag
    /// applied); `Some(slot)` = an acquired channel (shares the clock, no
    /// shift - see `sysid_lag_frames`).
    pub reference_slot: Option<usize>,
    /// The response channel's slot in the acquired frame.
    pub response_slot: usize,
    /// The operator-facing ids, carried through for labelling.
    pub reference_ch: Option<u32>,
    pub response_ch: u32,
}

/// One pair's measured FRF for the last control loop.
#[derive(Debug, Clone, Default)]
pub struct FrfPairResult {
    /// `|H|` per line.
    pub mag: Vec<f64>,
    /// Ordinary coherence per line, 0..1.
    pub coherence: Vec<f64>,
    /// Phase per line, RADIANS, wrapped to (-pi, pi].
    ///
    /// Published wrapped on purpose: the estimate itself wraps,
    /// and unwrapping is a DISPLAY choice the pane makes where the operator
    /// can see and toggle it. Unwrapping here would bake one interpretation
    /// into the measurement.
    pub phase: Vec<f64>,
}

/// What the core's guards have done to the control law's output in one run.
#[derive(Debug, Clone, Copy, Default, PartialEq, Serialize, Deserialize)]
pub struct LawGuardStats {
    /// Law calls made (seed, loops and level changes).
    pub calls: u64,
    /// Law calls whose output was not used (an error, a panic, a missed budget
    /// or a malformed drive).
    pub misses: u64,
    /// The largest change, dB, any line of a proposed drive asked for in one
    /// call, measured as the per-loop cap measures it (from the drive in force,
    /// rescaled by any commanded level change). Before the cap is applied.
    pub peak_change_db: f64,
    /// Lines the per-loop change cap held back, summed over the run.
    pub capped_lines: u64,
}

/// Soft-start climb duration when the operator set no explicit level ramp.
const DEFAULT_SOFT_START_S: f64 = 5.0;

/// How far the controlled stop ramps the level down before the run stops, dB.
pub const STOP_RAMP_DEPTH_DB: f64 = 40.0;

/// The fewest statistical degrees of freedom an envelope judgment rests on.
///
/// A Welch line at `DOF` degrees of freedom is a chi-squared variate: at 4 (two
/// averages) one line in eleven reads below a -6 dB abort floor by chance, at 16
/// (eight averages) about one in nine hundred. Judging the envelope on fewer than
/// 16 turns estimator scatter into aborts (2026-11-01, finding 5); at eight or
/// more averages per loop every loop qualifies and nothing waits.
pub const MIN_ENVELOPE_DOF: f64 = 16.0;

/// The host-side Random run service (Path B). Owns the control law + the plant
/// loop + the protection engines + capture + the event log.
pub struct RandomService {
    cfg: RandomTestConfig,
    loop_cfg: LoopConfig,
    /// The station backend, held from construction until `arm()` moves it into the
    /// [`PlantLoop`]. The service is HANDED a backend (the UI's station factory
    /// builds it) instead of manufacturing a `SimBackend` out of a plant description.
    /// `None` after arm - the loop owns it from then on, and there is no re-arm path
    /// (the UI rebuilds the whole service on every `random_configure`).
    backend: Option<Box<dyn hertzforge_hal::Backend>>,
    /// The station class the arm gate is given and the `SchedulingFault` retry rule
    /// keys off. Supplied with the backend, because the class is a property of what
    /// the backend is bound to, not of the backend type.
    station: hertzforge_module_abi::StationClass,
    table: ChannelTable,
    state: RunState,
    log: EventLog,

    // --- line grid + target (interpolated from the breakpoints onto the plant grid) --
    /// In-band window `[lo,hi)` on the line grid.
    band: (usize, usize),
    df_hz: f64,
    /// The FULL (0 dB) shaped target PSD on the line grid.
    full_target: Vec<f64>,
    /// The reference (target) line spectrum for the report.
    target_line: LineSpectrum,
    /// The DISPLAY reference (whole breakpoint span); see `Grid::display_target`.
    display_target: LineSpectrum,
    reference_grms: f64,

    // --- sysID artifacts -----------------------------------------------------------
    h_mag2: Vec<f64>,
    /// The identification's complex FRF, kept for the run's record only: control
    /// uses `h_mag2`, derived from the same estimate.
    h_complex: Vec<(f64, f64)>,
    coherence: Vec<f64>,
    band_coherence: f64,
    /// Each identified channel's own drive-to-channel `|H|^2`, by channel index:
    /// every control and every limit channel. A limit's notch maps its ceiling
    /// through its own channel's gain, never through the control composite's.
    channel_h_mag2: Vec<(u32, Vec<f64>)>,

    // --- control law + loop state ---------------------------------------------------
    /// Builds the run's control law at system identification (default: the shipped
    /// `HinvLaw` from `cfg.hinv`). See [`law`].
    law_factory: Arc<dyn LawFactory>,
    /// The clock every law call is timed on.
    law_clock: Arc<dyn LawClock>,
    /// The law, once system identification has seeded it.
    law: Option<Box<dyn ControlLaw + Send>>,
    /// The drive the core last ACCEPTED from the law: the drive in force, on the
    /// line grid, at [`Self::law_drive_level_db`]. Each loop synthesizes from it.
    /// Empty before the seed.
    law_drive: Vec<f64>,
    /// The level `law_drive` is at, dB (0 dB at the seed; every commanded level
    /// change moves it).
    law_drive_level_db: f64,
    /// What the guards have done this run.
    law_stats: LawGuardStats,
    /// Unusable law calls in a row (reset by a usable one).
    law_misses: u32,
    /// Set when `law_misses` reaches `law_guards.max_misses`: the reason the
    /// controlled stop is owed, taken at the next point the loop can stop.
    law_stop_due: Option<LawFaultReason>,
    /// Set when an AUTO schedule has held full level for its duration: the run
    /// ends with the controlled stop (the shutdown ramp), and its end is a
    /// completion, not an operator stop.
    schedule_complete: bool,
    /// Once the run is stopping for a law fault the law is not called again: the
    /// core holds the drive in force and the ramp takes it down.
    law_retired: bool,
    /// Per line: consecutive law outputs the change cap held back. A line at
    /// `hinv.divergence_n` is divergent by the core's own count, whatever the law
    /// reports.
    law_cap_streak: Vec<u32>,
    /// The current schedule level in dB (the feedforward rung).
    schedule_level_db: f64,
    /// The current level table index (AUTO) or the manual step position within the
    /// table for jump-to-level.
    level_index: usize,
    /// Measurement: when the previous segment's acquisition ended, so the
    /// inter-segment (AO-unfed) window can be timed.
    last_segment_end: Option<std::time::Instant>,
    /// Measurement: the last segment's timing, for a host to log.
    last_segment_timing: Option<SegmentTiming>,
    /// Measurement: start of the pre-acquisition (AO-unfed) phase.
    pre_segment_start: Option<std::time::Instant>,
    /// The most recent segment's non-empty driver diagnostics.
    last_driver_warnings: Vec<String>,
    /// Hold after sysID/gate for operator review before anything drives.
    /// Default ON - the expensive-article case is the one where being wrong is
    /// unrecoverable; a production operator turns it off once.
    review_after_sysid: bool,
    /// What the last segment boundary's arm/start did.
    last_boundary: Option<engine::BoundaryTrace>,
    /// Set by a live MANUAL -> AUTO takeover when the operator's current
    /// level sits BETWEEN rungs: the next dwell-elapse advances TO
    /// `table_db[level_index]` (the nearest rung above) instead of past it, so
    /// the resume never jumps more than one rung's worth.
    auto_resume_at_rung: bool,
    level_history: Vec<LevelHistoryEntry>,
    loop_count: u64,
    /// Control windows remaining in the ENGAGE SETTLE (2026-08-03): windows
    /// dominated by the deliberate restart transient, exempt from envelope
    /// judgment, law adaptation and divergence counting. Absolute protections
    /// (kinematic g, drive Vrms) stay live throughout.
    engage_settle_loops: u32,
    /// The ACCUMULATED control estimate (per-bin EMA of the composite measured
    /// PSD, 2026-08-03). The per-loop Welch estimate has only `2 x nAvg` DOF -
    /// at nAvg 4 that is sigma ~2.2 dB per line, and everything that consumed
    /// it raw was chasing that scatter: the LAW wrote it into the drive shape,
    /// the ENVELOPE alarmed on 114-123 of 991 lines at steady level on a
    /// perfect wire, the display drew fuzz where the operator expects the
    /// control line to sit ON the reference. The EMA (alpha 0.25) roughly
    /// quadruples the effective DOF within a second. Scaled in place on level
    /// change (the estimate is level-proportional power), carried per line to
    /// each segment's drive before that segment is folded in (so the average
    /// does not lag the law's own steps; see
    /// [`Self::carry_estimates_to_drive`]), cleared at engage.
    control_est: Option<Vec<f64>>,
    /// Loops folded into `control_est` since it last started (its warm-up count:
    /// the accumulator is a plain mean until it reaches its configured depth).
    est_loops: u32,
    /// The estimate of the level the run is at since the last level change, from
    /// loops measured at rest, with its loop count (2026-11-01, finding 5). The
    /// carried `control_est` keeps its depth across a change; this one sees a
    /// real excursion at the new level in full, and is judged for the abort once
    /// it holds [`MIN_ENVELOPE_DOF`], until it reaches the carried estimate's
    /// depth.
    fresh_est: Option<(Vec<f64>, u32)>,
    /// The drive behind the accumulated estimates, per line and carried to 0 dB:
    /// the drive the last segment folded into `control_est` was synthesized
    /// with. The next segment's drive is compared with it, and the estimates are
    /// carried to that drive before its measurement is folded in (see
    /// [`Self::carry_estimates_to_drive`]).
    est_drive: Option<Vec<f64>>,
    /// The level the operator COMMANDED (the ramp walks toward it; equal to
    /// `schedule_level_db` when no ramp is in flight).
    level_target_db: f64,
    /// The drive level ramp, walked per OUTPUT BLOCK by the playback step
    /// (2026-11-01, bench finding 2). `schedule_level_db` is the level the
    /// control loop works at and follows it at every segment boundary. A
    /// controlled stop is pending once `ramp.stop_requested()` is set; when the
    /// ramp-down arrives, the run stops. Aborts NEVER take this path.
    ramp: Arc<DriveRamp>,
    /// The soft-start floor this run engaged at, while the climb to the start
    /// level is still in progress (`None` = no soft start / already arrived).
    soft_start_floor_db: Option<f64>,
    /// The FRF pairs this run measures alongside the control loop.
    frf_pairs: Vec<FrfPairReq>,
    /// Last loop's results, one per requested pair, in the same order.
    frf_results: Vec<FrfPairResult>,
    /// The pipeline lag MEASURED at sysID, in frames.
    ///
    /// Applied to a DRIVE-referenced FRF pair and to nothing else:
    /// the drive is synthesized ahead of the response by the device queue, but
    /// two ACQUIRED channels share one clock and shifting either would
    /// manufacture a phase error out of nothing. Stored rather than
    /// re-measured per loop because it is a queue depth, not a variable.
    sysid_lag_frames: usize,
    /// The referenced identification's level steps, in the order they ran.
    sysid_level_steps: Vec<LevelStep>,
    /// The last synthesized drive record, kept so a DRIVE-referenced FRF pair
    /// has its reference signal (the drive is not an acquired channel), and so
    /// the trust gate's release can judge the held lines (see [`trust`]).
    last_drive_record: Vec<f64>,
    /// The trust gate's release of lines held at the identification for low
    /// coherence (see [`trust`]).
    trust_release: trust::TrustRelease,
    /// The previous loop's notch mask (fed back into LoopInputs, notch seam).
    notch_mask: Vec<bool>,
    /// The drive-PSD ceiling the notch applied last loop (`+inf` where unlimited).
    /// The envelope's low side follows it on the lines it held down.
    notch_ceiling: Vec<f64>,
    /// The drive ceiling scaled the drive down on the last loop.
    drive_held_at_ceiling: bool,
    /// Lines each limit profile held down last loop, in `limit_profiles` order:
    /// the log says when a limit starts and stops binding.
    limit_binding: Vec<usize>,
    /// Consecutive loops with a non-empty divergent-bin set (divergence caller contract).
    divergence_streak: u32,

    // --- last-loop measurements (for status + report) -------------------------------
    last_composite_psd: Option<Vec<f64>>,
    /// The last loop's own composite, from that loop's channel spectra alone
    /// (`last_composite_psd` is the estimate averaged over loops).
    last_loop_composite_psd: Option<Vec<f64>>,
    last_per_channel_psds: Vec<Vec<f64>>,
    last_drive_psd: Option<Vec<f64>>,
    last_measured_grms: Option<f64>,
    last_notch_lines: usize,
    last_alarm_lines: usize,
    last_abort_lines: usize,
    alarm_active: bool,

    // --- protection engines ---------------------------------------------------------
    envelope: Option<Envelope>,
    kinematic: Option<KinematicMonitor>,
    overloads: Vec<OverloadLatch>,
    /// The last plant segment's interleaved response samples (display tap for a
    /// hosting layer's raw time-domain stream). Empty before the first loop.
    last_segment_interleaved: Vec<f32>,
    /// Channel count of `last_segment_interleaved`'s interleave.
    last_segment_n_ch: usize,

    // --- plant loop + drive synth ---------------------------------------------------
    plant_loop: Option<PlantLoop>,
    /// Per-tick display tap, remembered so `arm()` can re-install it on
    /// the freshly built plant loop.
    block_observer: Option<engine::BlockObserver>,
    synth: Option<DriveSynth>,

    // --- capture --------------------------------------------------------------------
    capture: Option<CaptureSink>,
    data_root: PathBuf,
    /// Seconds elapsed at the current level (integrated in segment-seconds).
    elapsed_at_level_s: f64,
    /// AUTO capture window remaining (s) after a debounced level entry.
    auto_capture_remaining_s: f64,
    /// Time (s) since the last periodic snapshot.
    since_last_snapshot_s: f64,
    /// Whether a level-entry debounce is pending (settling) before the AUTO window opens.
    level_settle_remaining_s: f64,

    // --- feasibility + trip ---------------------------------------------------------
    feasibility: Option<FeasibilityDigest>,
    trip: Option<TripRecord>,
    /// The control estimate an envelope abort was judged on (the accumulated
    /// estimate, or a new level's own), so the record keeps the spectrum that
    /// tripped and not only the last accumulated one.
    trip_judged_psd: Option<Vec<f64>>,
    /// Whether an override was armed past a feasibility exceedance.
    override_ack: Option<String>,
}

/// The reference-on-the-line-grid state: everything the service derives from
/// `LoopConfig`'s `fs/nfft` rather than from the test config alone.
///
/// It exists as a type because it is derived TWICE - once at construction, and
/// again at arm if the station programmed a rate the loop did not ask for. Those
/// two derivations must be the same derivation; the alternative (a second copy of
/// the interpolation inlined in `arm_inner`) is exactly the duplicated derivation
/// that drifts, and here it would drift the ONE thing the arm-time rebuild exists to
/// keep true.
struct Grid {
    df_hz: f64,
    /// In-band window `[lo,hi)` on the line grid.
    band: (usize, usize),
    /// The FULL (0 dB) shaped target PSD on the line grid.
    full_target: Vec<f64>,
    /// The reference (target) line spectrum for the report.
    target_line: LineSpectrum,
    /// The reference across the WHOLE breakpoint span, for DISPLAY only.
    ///
    /// `full_target` is deliberately zeroed outside the interior control band:
    /// the loop must not chase lines the plant cannot resolve, and a nonzero
    /// out-of-band reference breaches the abort-LOW band spuriously. That is a
    /// CONTROL decision, and publishing it as the DISPLAY reference made the
    /// reference and alarm/abort bands stop a bin or two inside the operator's
    /// own test band while the axis started at the breakpoint (reported
    /// 2026-08-02: bands absent below ~25 Hz on a 20 Hz profile). The display
    /// draws the profile that was authored; the loop keeps its restriction.
    display_target: LineSpectrum,
}

impl Grid {
    /// Interpolate the reference onto `loop_cfg`'s COLA line grid; zero it outside
    /// the resolvable interior band (the demo/adversarial convention).
    fn derive(cfg: &RandomTestConfig, loop_cfg: &LoopConfig) -> Result<Self, ServiceError> {
        let df_hz = loop_cfg.df();
        let nbins = loop_cfg.nbins();
        let band = loop_cfg.band_bins();
        let f_max = df_hz * (nbins as f64 - 1.0);

        let line = cfg
            .breakpoints
            .interpolate(df_hz, f_max)
            .map_err(|e| ServiceError::Config(ConfigError::BadBreakpoints(e.to_string())))?;
        let mut full_target = vec![0.0f64; nbins];
        for (k, t) in full_target.iter_mut().enumerate().take(band.1).skip(band.0) {
            *t = line.psd.get(k).copied().unwrap_or(0.0);
        }
        let inband_energy: f64 = full_target[band.0..band.1].iter().sum();
        if inband_energy <= 0.0 {
            return Err(ServiceError::Config(ConfigError::BadConfig(
                "reference has no energy in the plant's resolvable band".into(),
            )));
        }

        let target_line = LineSpectrum {
            f0_hz: 0.0,
            df_hz,
            psd: full_target.clone(),
        };
        // The authored profile, un-restricted: every bin the breakpoints
        // resolve, so the drawn reference/bands span the whole test band.
        let display_target = LineSpectrum {
            f0_hz: 0.0,
            df_hz,
            psd: line.psd.clone(),
        };
        Ok(Grid {
            df_hz,
            band,
            full_target,
            target_line,
            display_target,
        })
    }
}

impl RandomService {
    /// Build a service for `cfg` against `table` on `backend`, validating the config
    /// up front and interpolating the reference onto the loop's line grid. `data_root`
    /// is the LOCAL capture root (resolved via [`default_data_root`] if `None`).
    ///
    /// `backend` + `station` replace the old `PlantConfig`'s Sim half. The
    /// service no longer manufactures its own plant, so a Random run can be pointed
    /// at an NI station without touching this crate. The backend is held (unopened)
    /// until `arm()`, which is where the old code built one.
    pub fn new(
        cfg: RandomTestConfig,
        table: ChannelTable,
        loop_cfg: LoopConfig,
        backend: Box<dyn hertzforge_hal::Backend>,
        station: hertzforge_module_abi::StationClass,
        data_root: Option<PathBuf>,
    ) -> Result<Self, ServiceError> {
        cfg.validate()?;
        table.validate().map_err(|e| {
            ServiceError::Config(ConfigError::BadConfig(format!("channel table: {e}")))
        })?;

        let nbins = loop_cfg.nbins();
        let grid = Grid::derive(&cfg, &loop_cfg)?;
        let Grid {
            df_hz,
            band,
            full_target,
            target_line,
            display_target,
        } = grid;
        let reference_grms = cfg.breakpoints.grms_of_table().unwrap_or(0.0);

        // The overload latches: one per enabled non-drive channel.
        let overloads: Vec<OverloadLatch> = table
            .channels
            .iter()
            .filter(|c| c.enabled && c.role != ChannelRole::Drive)
            .map(|c| OverloadLatch {
                channel_index: c.index,
                range_max: c.range_max,
                latched: false,
            })
            .collect();

        let data_root = data_root.unwrap_or_else(default_data_root);
        let shutdown_ramp_s = cfg.shutdown_ramp_s;

        Ok(RandomService {
            cfg,
            loop_cfg,
            backend: Some(backend),
            station,
            table,
            state: RunState::Idle,
            log: EventLog::default(),
            band,
            df_hz,
            full_target,
            target_line,
            display_target,
            reference_grms,
            h_mag2: vec![0.0; nbins],
            h_complex: Vec::new(),
            coherence: vec![0.0; nbins],
            band_coherence: 0.0,
            channel_h_mag2: Vec::new(),
            law_factory: law::default_factory(),
            law_clock: law::default_clock(),
            law: None,
            law_drive: Vec::new(),
            law_drive_level_db: 0.0,
            law_stats: LawGuardStats::default(),
            law_misses: 0,
            law_stop_due: None,
            schedule_complete: false,
            law_retired: false,
            law_cap_streak: Vec::new(),
            schedule_level_db: 0.0,
            level_index: 0,
            auto_resume_at_rung: false,
            last_segment_end: None,
            last_segment_timing: None,
            pre_segment_start: None,
            last_driver_warnings: Vec::new(),
            review_after_sysid: true,
            last_boundary: None,
            level_history: Vec::new(),
            loop_count: 0,
            engage_settle_loops: 0,
            control_est: None,
            est_loops: 0,
            fresh_est: None,
            est_drive: None,
            level_target_db: 0.0,
            ramp: Arc::new(DriveRamp::new(STOP_RAMP_DEPTH_DB, shutdown_ramp_s)),
            soft_start_floor_db: None,
            frf_pairs: Vec::new(),
            frf_results: Vec::new(),
            sysid_lag_frames: 0,
            sysid_level_steps: Vec::new(),
            last_drive_record: Vec::new(),
            trust_release: trust::TrustRelease::default(),
            notch_mask: Vec::new(),
            notch_ceiling: Vec::new(),
            drive_held_at_ceiling: false,
            limit_binding: Vec::new(),
            divergence_streak: 0,
            last_composite_psd: None,
            last_loop_composite_psd: None,
            last_per_channel_psds: Vec::new(),
            last_drive_psd: None,
            last_measured_grms: None,
            last_notch_lines: 0,
            last_alarm_lines: 0,
            last_abort_lines: 0,
            alarm_active: false,
            envelope: None,
            kinematic: None,
            last_segment_interleaved: Vec::new(),
            last_segment_n_ch: 0,
            overloads,
            plant_loop: None,
            block_observer: None,
            synth: None,
            capture: None,
            data_root,
            elapsed_at_level_s: 0.0,
            auto_capture_remaining_s: 0.0,
            since_last_snapshot_s: 0.0,
            level_settle_remaining_s: 0.0,
            feasibility: None,
            trip: None,
            trip_judged_psd: None,
            override_ack: None,
        })
    }

    /// Build the run's control law with `factory` instead of the shipped
    /// `HinvLaw`. Configure-time: the law is built at the next system
    /// identification. Every core guard applies to whatever it builds.
    pub fn with_law_factory(mut self, factory: Arc<dyn LawFactory>) -> Self {
        self.law_factory = factory;
        self
    }

    /// Time law calls on `clock` instead of the monotonic wall clock (a test makes
    /// a law slow deterministically this way). Configure-time.
    pub fn with_law_clock(mut self, clock: Arc<dyn LawClock>) -> Self {
        self.law_clock = clock;
        self
    }

    // --- introspection --------------------------------------------------------------

    /// The last loop's own composite control PSD on the line grid, measured
    /// from that loop's channel spectra alone; `None` before the first loop.
    /// The report's `final_composite_psd` is the control estimate, the average
    /// over loops the law and the envelope act on; this is what the loop
    /// itself measured, the same quantity as the channel spectra.
    pub fn last_loop_composite_psd(&self) -> Option<&[f64]> {
        self.last_loop_composite_psd.as_deref()
    }

    /// The drive PSD the last loop synthesized (after the notch and the drive
    /// ceiling), on the line grid; `None` before the first loop.
    pub fn last_drive_psd(&self) -> Option<&[f64]> {
        self.last_drive_psd.as_deref()
    }

    /// What the core's guards have done to the control law's output this run.
    pub fn law_guard_stats(&self) -> LawGuardStats {
        self.law_stats
    }

    /// The name the run's control law gives itself, once it is built.
    pub fn law_name(&self) -> Option<&str> {
        self.law.as_ref().map(|l| l.name())
    }

    pub fn state(&self) -> RunState {
        self.state
    }
    /// The config this service was built from. Exposed so a caller holding ONLY a
    /// configured service can rebuild an equivalent one without re-asking the UI to
    /// reassemble the config - the operator's Reset escape hatch (`RandomState::reset`)
    /// must work even when the UI's assembled config is momentarily un-buildable, which
    /// is exactly the state that stranded the 2026-07-30 real-chassis run.
    pub fn config(&self) -> &RandomTestConfig {
        &self.cfg
    }
    /// The loop this service will run (or is running). Before `arm()` it is what the
    /// caller supplied; after `arm()` it is what the STATION programmed - the two
    /// differ whenever the device coerced the rate, and this accessor is how a caller
    /// or a test reads which one it got.
    pub fn loop_config(&self) -> &LoopConfig {
        &self.loop_cfg
    }
    /// The REALIZED line resolution (Hz/bin) every spectrum in this run is binned
    /// against. Distinct from the REQUESTED `RandomTestConfig::df_hz` the report
    /// records: after an arm-time rate adoption the two are not the same number.
    pub fn realized_df_hz(&self) -> f64 {
        self.df_hz
    }
    pub fn log(&self) -> &EventLog {
        &self.log
    }
    pub fn band_coherence(&self) -> f64 {
        self.band_coherence
    }
    /// What the last segment boundary's arm/start did.
    pub fn last_boundary(&self) -> Option<engine::BoundaryTrace> {
        self.last_boundary
    }

    /// The most recent segment's DRIVER diagnostics, if any.
    pub fn last_driver_warnings(&self) -> &[String] {
        &self.last_driver_warnings
    }

    /// The last segment's drive-continuity timing, for a host to log.
    /// `None` before the first segment.
    pub fn last_segment_timing(&self) -> Option<SegmentTiming> {
        self.last_segment_timing
    }

    pub fn schedule_level_db(&self) -> f64 {
        self.schedule_level_db
    }
    /// The level the operator or the ladder last COMMANDED, dB. While a level ramp
    /// is in flight [`Self::schedule_level_db`] walks toward this; once it arrives
    /// the two are equal. A controlled stop's ramp-down target is reported here too.
    pub fn commanded_level_db(&self) -> f64 {
        self.level_target_db
    }

    /// The drive level ramp. A front end reads the level the drive is at now
    /// from it (the control loop's own level moves at segment boundaries), and
    /// may start the controlled stop from another thread with
    /// [`DriveRamp::request_stop`]: the ramp-down then starts at the next output
    /// block rather than the next control loop. Follow it with
    /// [`Self::request_stop`] on the run thread.
    pub fn drive_ramp(&self) -> Arc<DriveRamp> {
        self.ramp.clone()
    }

    /// The level the drive was at when the controlled stop was requested, once
    /// it has been.
    pub fn stop_requested_db(&self) -> Option<f64> {
        self.ramp.stop_requested()
    }
    /// Whether an AUTO schedule held full level for its whole duration. The run
    /// then ends through the controlled stop, and this marks the end as the
    /// schedule's own.
    pub fn schedule_complete(&self) -> bool {
        self.schedule_complete
    }
    /// The in-band gRMS of the FULL (0 dB) shaped target.
    pub fn full_target_grms(&self) -> f64 {
        Self::inband_rms(&self.full_target, self.band, self.df_hz)
    }
    /// The trip record if the run aborted, or stopped because its control law
    /// stopped producing a usable drive ([`TripKind::LawFault`], with the run
    /// `Stopped`).
    /// The composite control PSD an envelope abort was judged on (absolute, on the
    /// run's grid); `None` unless the envelope aborted the run.
    pub fn trip_judged_psd(&self) -> Option<&[f64]> {
        self.trip_judged_psd.as_deref()
    }

    pub fn trip(&self) -> Option<&TripRecord> {
        self.trip.as_ref()
    }
    pub fn feasibility(&self) -> Option<&FeasibilityDigest> {
        self.feasibility.as_ref()
    }

    fn transition(&mut self, to: RunState) {
        let from = self.state;
        if from != to {
            self.state = to;
            self.log.push(EventKind::StateChange { from, to });
        }
    }

    // --- feasibility + arming (the ladder's first rung) -----------------------------

    /// Run the pre-test feasibility assessment. Transitions
    /// `Idle -> Feasibility`; if the shaker force/kinematics are Exceeded, parks at
    /// `FeasibilityBlocked` (arming hard-blocked until [`Self::arm_with_override`]).
    /// Returns the feasibility report. No shaker configured => a permissive Advisory
    /// report + a note (feasibility not evaluated).
    pub fn assess_feasibility(&mut self) -> Result<FeasibilityReport, ServiceError> {
        if !matches!(self.state, RunState::Idle) {
            return Err(ServiceError::BadState(format!(
                "assess_feasibility from {:?}",
                self.state
            )));
        }
        self.transition(RunState::Feasibility);

        let report = match &self.cfg.shaker {
            None => {
                self.log.push(EventKind::Note {
                    text: "No shaker configured; feasibility NOT evaluated. Arming \
                           allowed without a shaker-limit block."
                        .into(),
                });
                FeasibilityReport {
                    items: Vec::new(),
                    overall: hertzforge_shaker_db::Verdict::NotEvaluated,
                    assumptions: vec!["No shaker record configured.".into()],
                }
            }
            Some(shaker) => {
                // Prefer the analytic table kinematics (exact per-segment integrals).
                FeasibilityCalculator::assess_with_table(
                    shaker,
                    self.cfg.moving_mass,
                    self.cfg.geometry,
                    &self.cfg.breakpoints,
                    &self.target_line,
                    self.cfg.crest_factor,
                )
                .unwrap_or_else(|_| {
                    FeasibilityCalculator::assess(
                        shaker,
                        self.cfg.moving_mass,
                        self.cfg.geometry,
                        &self.target_line,
                        self.cfg.crest_factor,
                    )
                })
            }
        };

        self.log.push(EventKind::Feasibility {
            overall: report.overall.to_string(),
            exceeded: report.exceeded(),
            has_advisory: report.has_advisory(),
        });
        let shaker_name = self
            .cfg
            .shaker
            .as_ref()
            .map(|s| s.name.clone())
            .unwrap_or_else(|| "(no shaker configured)".into());
        self.feasibility = Some(FeasibilityDigest {
            report: report.clone(),
            shaker_name,
            override_ack: None,
        });

        if report.exceeded() {
            self.transition(RunState::FeasibilityBlocked);
        }
        Ok(report)
    }

    /// Arm the run. Requires feasibility to have passed (not Exceeded). On an
    /// exceedance use [`Self::arm_with_override`] instead. Arming opens the plant
    /// loop and moves to `SysId` (the caller then drives [`Self::run_sysid`]).
    pub fn arm(&mut self) -> Result<(), ServiceError> {
        match self.state {
            RunState::Feasibility => self.arm_inner(),
            RunState::FeasibilityBlocked => Err(ServiceError::BadState(
                "arming HARD-BLOCKED: feasibility Exceeded; use arm_with_override(ack)".into(),
            )),
            _ => Err(ServiceError::BadState(format!("arm from {:?}", self.state))),
        }
    }

    /// Arm past a feasibility exceedance with an explicit operator acknowledgment.
    /// Logs the ack verbatim and records it in the feasibility digest.
    pub fn arm_with_override(&mut self, ack: &str) -> Result<(), ServiceError> {
        if !matches!(self.state, RunState::FeasibilityBlocked) {
            return Err(ServiceError::BadState(format!(
                "arm_with_override from {:?} (only valid when FeasibilityBlocked)",
                self.state
            )));
        }
        if ack.trim().is_empty() {
            return Err(ServiceError::BadState(
                "override acknowledgment must not be empty".into(),
            ));
        }
        self.override_ack = Some(ack.to_string());
        if let Some(d) = self.feasibility.as_mut() {
            d.override_ack = Some(ack.to_string());
        }
        self.log.push(EventKind::OverrideAck {
            ack: ack.to_string(),
        });
        self.arm_inner()
    }

    /// Open the plant loop + drive synth and enter SysId. Shared by both arm paths.
    fn arm_inner(&mut self) -> Result<(), ServiceError> {
        let backend = self.backend.take().ok_or_else(|| {
            ServiceError::Plant(
                "the station backend was already consumed by an earlier arm; rebuild the \
                 service to run again"
                    .into(),
            )
        })?;
        // The ENGINE table: the operator table plus a synthetic Drive row when
        // it carries none - the same pattern the recorder uses, for the same
        // reason. `Backend::configure` REPLACES the backend's assignments from
        // the table it is handed; a drive-less table wipes the factory-derived
        // AO, so the NI backend builds no AO task, derives no clock routing,
        // and the clock resolves Unknown - the arm gate then refuses a pair
        // the proven set covers. Found on the first real-chassis Random arm
        // (2026-07-30); invisible on NI-SIM because its pass condition was
        // non-convergence, which a driveless run also satisfies.
        let engine_table = engine_table_with_drive(&self.table);
        // `&mut self.loop_cfg`: the loop comes back describing what the STATION will
        // really run, not what this service asked for. Everything below is built from
        // the adopted config - which is the whole point, and the ordering is the fix.
        let station = self.station;
        let plant_loop = PlantLoop::open(backend, station, &mut self.loop_cfg, engine_table)
            .map_err(ServiceError::Plant)?;
        let adoption = *plant_loop.adoption();
        // Re-install the display tap on the new loop.
        let mut plant_loop = plant_loop;
        plant_loop.set_block_observer(self.block_observer.clone());
        self.plant_loop = Some(plant_loop);

        // The station programmed a rate this service did not ask for, so every
        // grid-denominated thing built at construction describes the wrong loop.
        // Rebuild them from the adopted config BEFORE the synth, the envelope and the
        // kinematic monitor are built below.
        //
        // The breakpoint table and the band edges are Hz-denominated, so they carry
        // across unchanged; what moves is `df`, the bin window they land in, and the
        // interpolated target. See `LoopConfig::adopt_station_actual`.
        if adoption.grid_changed() {
            let grid = Grid::derive(&self.cfg, &self.loop_cfg)?;
            self.df_hz = grid.df_hz;
            self.band = grid.band;
            self.full_target = grid.full_target;
            self.target_line = grid.target_line;
            self.display_target = grid.display_target;
            let nbins = self.loop_cfg.nbins();
            self.h_mag2 = vec![0.0; nbins];
            self.h_complex = Vec::new();
            self.coherence = vec![0.0; nbins];
            self.channel_h_mag2 = Vec::new();
        }
        if adoption.rate_changed() || adoption.guards_restored() {
            self.log.push(EventKind::StationAdopted {
                station: adoption.station.to_string(),
                requested_fs_hz: adoption.before.fs_hz,
                actual_fs_hz: adoption.after.fs_hz,
                df_hz: adoption.after.df_hz,
                control_lines: adoption.after.lines,
                block_frames: adoption.after.block_frames,
                scheduling_guards_restored: adoption.guards_restored(),
            });
        }

        self.synth = Some(DriveSynth::new(&self.loop_cfg));

        // Build the frequency-domain envelope on the line grid, then
        // RESTRICT it to the CONTROL band: the reference resolves across the whole
        // breakpoint span, but the loop only drives the interior band the plant can
        // resolve (the target is zeroed outside it). Out-of-band lines the loop cannot
        // fill would breach the abort-LOW band spuriously (measured ~ noise floor << a
        // nonzero out-of-band reference). Zeroing the envelope where the control target
        // is zero makes the alarm/abort check track exactly the driven band.
        let f_max = self.df_hz * (self.loop_cfg.nbins() as f64 - 1.0);
        match Envelope::from_table_on_grid(
            &self.cfg.breakpoints,
            self.df_hz,
            f_max,
            self.cfg.alarm_db,
            self.cfg.abort_db,
        ) {
            Ok(mut env) => {
                let n = env.reference.psd.len();
                for k in 0..n {
                    let driven = self.full_target.get(k).copied().unwrap_or(0.0) > 0.0;
                    if !driven {
                        // Out of the control band: no breach possible (matches the
                        // reference's own `<= 0` out-of-band skip in Envelope::check).
                        env.reference.psd[k] = 0.0;
                        env.alarm_hi[k] = f64::INFINITY;
                        env.alarm_lo[k] = 0.0;
                        env.abort_hi[k] = f64::INFINITY;
                        env.abort_lo[k] = 0.0;
                    }
                }
                self.envelope = Some(env);
            }
            Err(e) => self.log.push(EventKind::Note {
                text: format!("envelope not built ({e}); envelope protection disabled this run"),
            }),
        }

        // Build the kinematic monitor (reactive tri-field) from the channel table.
        // It is fed from the first identification segment on.
        self.kinematic = self.build_kinematic();

        self.notch_mask = vec![false; self.loop_cfg.nbins()];
        self.notch_ceiling = Vec::new();
        self.drive_held_at_ceiling = false;
        self.limit_binding = Vec::new();
        self.transition(RunState::SysId);
        Ok(())
    }

    // --- sysID + coherence gate ------------------------------------------------

    /// Run the pre-test system-ID. Drives a band-limited excitation for a few
    /// segments, estimates `|H|^2` + coherence, seeds the control law, and computes the
    /// band coherence. Transitions `SysId -> CoherenceGate`. `pretest_segments` bounds
    /// the sysID length (>= 1).
    ///
    /// The LEVEL: with `pretest_reference_db` set, the drive is stepped from
    /// `pretest_start_vrms` until the control response sits at the reference rms
    /// plus that many dB, then held there for the identification record (see
    /// [`RandomTestConfig::pretest_reference_db`]); a level the ceiling cannot
    /// reach is refused with [`ServiceError::SysIdLevelUnreachable`]. Without
    /// it, the legacy absolute level: `sysid_level_db` of a 0.05 base, bounded by
    /// the pretest Vrms floor and ceiling.
    ///
    /// PROTECTION (2026-11-01, bench finding 1): every identification segment,
    /// the level steps included, runs under the same absolute aborts as a control
    /// loop: the drive-Vrms abort, the engine's raw-ring watchdog and the
    /// kinematic monitor. A trip ends the identification with the run
    /// `Aborted` and the trip recorded, and this returns `Ok(())`; the caller
    /// reads the state. Before, a watchdog trip only shortened a segment and the
    /// monitor was not fed at all: on the bench a 0.4 g abort sat under 48
    /// blocks peaking at 0.608 g for the whole identification and nothing
    /// tripped.
    pub fn run_sysid(&mut self, pretest_segments: usize) -> Result<(), ServiceError> {
        if !matches!(self.state, RunState::SysId) {
            return Err(ServiceError::BadState(format!(
                "run_sysid from {:?}",
                self.state
            )));
        }
        let (band, nbins, df) = (self.band, self.loop_cfg.nbins(), self.df_hz);
        // The level the identification is said to run at, for a trip's record.
        self.schedule_level_db = self
            .cfg
            .pretest_reference_db
            .unwrap_or(self.cfg.sysid_level_db);
        // The excitation's SHAPE: flat in band, or (operator knob) proportional to
        // the reference in band so a resonant article gets its energy where the
        // run will put it. Normalized to 1 V rms; the level is set below.
        let mut pretest_psd = vec![0.0f64; nbins];
        if self.cfg.shaped_pretest {
            let mean = {
                let sl = &self.full_target[band.0..band.1.min(self.full_target.len())];
                let m = sl.iter().sum::<f64>() / sl.len().max(1) as f64;
                if m > 0.0 {
                    m
                } else {
                    1.0
                }
            };
            for (p, &t) in pretest_psd[band.0..band.1]
                .iter_mut()
                .zip(self.full_target[band.0..].iter())
            {
                *p = (t / mean).max(0.0);
            }
        } else {
            for p in pretest_psd[band.0..band.1].iter_mut() {
                *p = 1.0;
            }
        }
        let unit_vrms = Self::psd_vrms(&pretest_psd, df);
        if unit_vrms > 0.0 {
            let k = 1.0 / (unit_vrms * unit_vrms);
            for p in pretest_psd.iter_mut() {
                *p *= k;
            }
        }
        let drive_vrms = match self.cfg.pretest_reference_db {
            Some(level_db) => match self.sysid_drive_for_level(&pretest_psd, level_db)? {
                Some(v) => v,
                None => return Ok(()), // a protection tripped; the run is Aborted
            },
            None => self.legacy_sysid_drive_vrms(unit_vrms),
        };
        for p in pretest_psd.iter_mut() {
            *p *= drive_vrms * drive_vrms;
        }

        // The FULL pretest record, not the last segment (the 2026-08-03 arm-refused
        // defect). The estimate used to keep only the final segment, whose length is
        // `nAvg x nPts` frames - at the operator's 1024 x 4 that is 4096 samples,
        // SHORTER than this chassis's measured ~2900-frame pipeline lag at fs 16384.
        // The lag search (capped at a third of the record) could not even reach the
        // true peak, alignment stayed off, and band coherence on a perfectly-jumpered
        // loop read 0.140 - the same failure class an earlier jumpered-loop defect
        // measured at ~0.04. The wire stream is gapless across segment boundaries (the
        // engine carries its queue across segments), so concatenation is a valid longer
        // look at the same signals.
        let mut all_drive: Vec<f64> = Vec::new();
        let mut all_resp: Vec<f64> = Vec::new();
        // Each control's and each limit channel's own response record, so the
        // identification has every one's own transfer function from the drive.
        let ident_channels = self.identified_channels();
        let mut all_chan: Vec<Vec<f64>> = vec![Vec::new(); ident_channels.len()];
        let segs = pretest_segments.max(1);
        // Record floor: one second of lag headroom plus eight estimation
        // windows. `pretest_segments` is a MINIMUM; a configuration whose
        // segments are short simply runs more of them instead of silently
        // producing an estimate too short to align. The cap bounds a
        // misconfigured loop, not a healthy one.
        let min_record = self.loop_cfg.fs_hz as usize + 8 * self.loop_cfg.nfft;
        // The EXTENSION is bounded in TIME, not just in segments: at a large
        // block size one segment is seconds long, so "up to 64 more" was a
        // multi-minute pretest nobody asked for. A pretest that cannot satisfy
        // the record floor within this budget proceeds with what it has and
        // says so - the coherence gate then judges the shorter estimate on its
        // merits, which is the honest outcome.
        const MAX_EXTEND_S: f64 = 20.0;
        let seg_s = self.loop_cfg.segment_seconds().max(1e-6);
        let max_extra = ((MAX_EXTEND_S / seg_s).ceil() as usize).clamp(1, 64);
        let mut ran = 0usize;
        while ran < segs || (all_drive.len() < min_record && ran < segs + max_extra) {
            // The wall tracks nfft, NOT segment length (measured
            // 2026-08-04: nfft 16384 x nAvg 8 makes the same 131072-frame
            // segment as nfft 32768 x nAvg 4 and PASSES, while nfft 32768 fails
            // at nAvg 2 with a segment HALF that size). So the suspect is work
            // that scales with nfft and happens while the AO is running on a
            // finite buffer - and synthesis is exactly that. Nothing writes AO
            // during it, so a synth longer than the committed AO queue starves
            // the output before the segment's first tick. (The synthesis is timed
            // inside `sysid_segment`.)
            //
            // STEP 4. Drive and response are each CORRECT (ratio 1.0076,
            // in-band fraction 0.9991 at nfft 32768) yet do not correlate, so
            // the fault is in the PAIRING. The concatenated records only line
            // up if every segment contributes the SAME count to both; a
            // per-segment mismatch drifts the two apart cumulatively, and no
            // single global lag can align a drift - which is exactly what a
            // collapsed xcorr peak looks like.
            // A SHORT segment is a FAULT, not a short read (root cause of the nPts
            // 32768 coherence hold, 2026-08-03). At nfft 32768 the acquisition returned
            // 2304 frames against a 131072-frame drive - every segment, silently - and
            // the concatenated records were then paired sample-for-sample as if they
            // matched. Two individually PERFECT signals produced an uncorrelated FRF
            // and a 0.15 coherence hold, and every earlier check missed it because a
            // short record still passes a spectral test: the drive matched its command,
            // the response carried the driven band, and neither check looked at LENGTH.
            //
            // 2304 = the engine's staging deadman (2048) plus one 256-frame
            // tick, so the pretest was hitting the same AO stall already fixed
            // for the control loop - but here it truncated instead of
            // faulting, because nothing checked.
            // A kinematic trip ends a segment early for a reason of its own; it now
            // ends the identification (`sysid_segment` returns `None`), so the
            // length guard below only ever sees segments that ran to their budget.
            // A FAULTED engine stop is an ERROR (`sysid_segment` returns it), never
            // a short record the length guard could excuse (2026-08-03).
            let Some((drive, seg)) = self.sysid_segment(&pretest_psd, ran)? else {
                return Ok(()); // a protection tripped; the run is Aborted
            };
            let r = self.composite_control_signal(&seg);
            if r.len() != drive.len() {
                return Err(ServiceError::Plant(format!(
                    "pretest segment {ran} returned {} response samples against a {} \
                     sample drive (nfft {}). A truncated acquisition cannot be paired \
                     with a full drive record - the FRF built from it would be \
                     meaningless and the coherence gate would read it as a bad setup \
                     rather than a short read.",
                    r.len(),
                    drive.len(),
                    self.loop_cfg.nfft
                )));
            }
            for (rec, &idx) in all_chan.iter_mut().zip(ident_channels.iter()) {
                rec.extend(seg.channel(self.slot_of(idx).unwrap_or(0)));
            }
            all_resp.extend(r);
            all_drive.extend(drive);
            ran += 1;
        }
        if all_drive.len() < min_record {
            self.log.push(EventKind::Note {
                text: format!(
                    "pretest record {} samples is short of the {} wanted for lag                      alignment (extension capped at {:.0} s); the gate judges this                      estimate as measured",
                    all_drive.len(),
                    min_record,
                    MAX_EXTEND_S
                ),
            });
        }
        // STEP 2 - INSTRUMENTATION ONLY, no fix (four hypotheses have
        // already died on this defect; the deliverable here is a NUMBER).
        //
        // The question nobody has asked: is the SYNTHESIZED DRIVE at this
        // block size what we asked for? Everything measured so far compared
        // drive against response together, so a synthesis fault and an
        // acquisition fault look identical. This compares the drive against
        // its OWN command and needs no response at all.
        //
        // Measured on the LAST pretest segment, not the first:
        // the first is the COLA start-up ramp and would read low at EVERY
        // block size, for a reason that is not the bug.
        //
        // PASS CONDITION, stated before running it: the ratio
        // reads ~1.0 at nfft 8192 (known good). If it ALSO reads ~1.0 at
        // 32768, synthesis is EXONERATED and the next look is the response
        // record - not another synthesis theory.
        {
            let tail = all_drive.len().saturating_sub(self.loop_cfg.window_len());
            let last_seg = &all_drive[tail..];
            if last_seg.len() >= nbins {
                let (_f, dpsd) = hertzforge_dsp::spectrum::psd_welch(
                    last_seg,
                    self.loop_cfg.fs_hz,
                    self.loop_cfg.nfft,
                    self.loop_cfg.overlap,
                );
                let band_rms = |p: &[f64]| -> f64 {
                    let hi = band.1.min(p.len());
                    if band.0 >= hi {
                        return 0.0;
                    }
                    (p[band.0..hi].iter().sum::<f64>() * df).max(0.0).sqrt()
                };
                let commanded = band_rms(&pretest_psd);
                let realized = band_rms(&dpsd);
                let ratio = if commanded > 0.0 {
                    realized / commanded
                } else {
                    f64::NAN
                };
                self.log.push(EventKind::Note {
                    text: format!(
                        "sysID drive check (nfft {}): commanded band-RMS {commanded:.6},                          realized {realized:.6}, ratio {ratio:.4} (1.0 = synthesis                          delivers what was asked)",
                        self.loop_cfg.nfft
                    ),
                });
            }
        }

        // STEP 3. Synthesis is EXONERATED (drive/command ratio 1.0076 at
        // nfft 32768 vs 1.0131 at 8192 - measured 2026-08-03), so the fault is
        // downstream of the drive. This is the response half of the same
        // question: does the RESPONSE contain the band we drove?
        //
        // On a jumpered loop the response IS the drive, so band-RMS should
        // track the drive's within the loopback gain and the in-band/total
        // ratio should be near 1. A response whose energy sits OUTSIDE the
        // driven band would mean the acquisition is not looking where we think
        // (a rate/grid mismatch), which is the remaining family after
        // synthesis, lag range, and the COLA ramp were each refuted.
        {
            let tail = all_resp.len().saturating_sub(self.loop_cfg.window_len());
            let last_seg = &all_resp[tail..];
            if last_seg.len() >= nbins {
                let (_f, rpsd) = hertzforge_dsp::spectrum::psd_welch(
                    last_seg,
                    self.loop_cfg.fs_hz,
                    self.loop_cfg.nfft,
                    self.loop_cfg.overlap,
                );
                let hi = band.1.min(rpsd.len());
                let inband: f64 = if band.0 < hi {
                    rpsd[band.0..hi].iter().sum()
                } else {
                    0.0
                };
                let total: f64 = rpsd.iter().sum();
                let frac = if total > 0.0 {
                    inband / total
                } else {
                    f64::NAN
                };
                self.log.push(EventKind::Note {
                    text: format!(
                        "sysID response check (nfft {}): in-band RMS {:.6}, total RMS \
                         {:.6}, in-band fraction {frac:.4} (near 1.0 = the response \
                         carries the band we drove)",
                        self.loop_cfg.nfft,
                        (inband * df).max(0.0).sqrt(),
                        (total * df).max(0.0).sqrt()
                    ),
                });
            }
        }

        let mut last_drive = all_drive;
        let mut last_resp = all_resp;

        // ALIGN drive and response by the pipeline lag - MEASURED, not derived -
        // before estimating.
        //
        // On a hardware station the response trails the drive by the output
        // lookahead, the device group delay, AND device/USB FIFO depths no caps
        // field reports. H and coherence correlate the two SIGNALS, so without the
        // shift every nfft window pairs the drive with a DIFFERENT random segment
        // and in-band coherence on a perfectly coherent jumpered wire reads ~0.04 -
        // what the first remote Random run measured (2026-08-01); TWR fixed
        // the identical failure at its 0.010. Deriving the lag
        // (`PlantLoop::pipeline_lag_frames`) was tried first and UNDERSHOOTS on the
        // real cDAQ: derived 295 frames, xcorr truth 1449 (`ni_lag_xcorr`,
        // 2026-08-01) - the committed device queue is invisible to caps. So sysID
        // measures its own lag from the signals it already has: the pretest is
        // known noise, and the xcorr peak IS the pipeline. The Sim plant peaks at 0
        // and the shift is a no-op, which is why every Sim gate passed while the
        // hardware gate held. Gate 6's "RUN CLEAN" evidence never exercised this
        // estimate - a result that cannot fail is not evidence.
        //
        // A peak that is not decisively above the correlation floor leaves the
        // alignment OFF: a wrong confident shift would manufacture coherence where
        // there is none, and the gate's job is to refuse exactly that run.
        let band_hi_hz = band.1 as f64 * df;
        let (lag, peak_r, searched) = measured_pipeline_lag(
            &last_drive,
            &last_resp,
            self.loop_cfg.fs_hz,
            band_hi_hz,
            self.loop_cfg.window_len(),
            true,
        );
        // Instrumentation: the alignment is the single point where a
        // healthy jumper turns into an unusable FRF, and until now its inputs
        // were invisible. Peak |r| near 0.8 is a wired path; near the 0.2
        // threshold means the search did not find the pipeline and the
        // estimate that follows is worthless.
        // Needs this later for drive-referenced FRF pairs.
        self.sysid_lag_frames = lag;
        self.log.push(EventKind::Note {
            text: format!(
                "sysID align: record {} samples, nfft {}, lag {lag} frames, peak |r|                  {peak_r:.3}, searched {searched} lags",
                last_drive.len(),
                self.loop_cfg.nfft
            ),
        });
        if lag > 0 && lag < last_resp.len() {
            last_resp.drain(..lag);
            last_drive.truncate(last_resp.len());
            for rec in all_chan.iter_mut() {
                if lag < rec.len() {
                    rec.drain(..lag);
                }
                rec.truncate(last_drive.len());
            }
        }

        // Each identified channel's own H + coherence from the drive, then the
        // control composite built by the SAME rule (weights and mode) the loop
        // composites the control PSDs with: the drive is common, so each control's
        // PSD is `|H_i|^2` times the drive's, and the composite's gain is the
        // composite of the `|H_i|^2`.
        //
        // The estimate is H1, `Gxy/Gxx`: response noise averages out of the cross
        // spectrum, where `sqrt(Gyy/Gxx)` reads high by 1/coherence in power and
        // would seed the drive that much low wherever the response SNR is poor
        // (the bottom of a shaker's band). The drive is the commanded signal, so
        // there is no input noise to bias H1 low.
        let per_channel: Vec<ChannelEstimate> = all_chan
            .iter()
            .map(|rec| {
                hertzforge_dsp::frf::h_estimate_h1_with_coherence(
                    &last_drive,
                    rec,
                    self.loop_cfg.fs_hz,
                    self.loop_cfg.nfft,
                )
            })
            .collect();
        let n_controls = self.cfg.control.channels.len();
        let (h, mag2, coh) = composite_identification(
            &per_channel[..n_controls.min(per_channel.len())],
            &self.cfg.control.weights(),
            self.cfg.control.mode,
        )?;
        self.channel_h_mag2 = ident_channels
            .iter()
            .zip(per_channel.iter())
            .map(|(&idx, (hc, _))| {
                let mut m: Vec<f64> = hc.iter().map(|&(re, im)| re * re + im * im).collect();
                m.resize(nbins, 0.0);
                (idx, m)
            })
            .collect();
        self.h_mag2 = mag2;
        self.h_complex = h;
        if self.h_mag2.len() < nbins {
            self.h_mag2.resize(nbins, 0.0);
        }
        self.coherence = coh;
        if self.coherence.len() < nbins {
            self.coherence.resize(nbins, 0.0);
        }
        self.begin_trust_release();

        // Band coherence = mean coherence over the in-band window.
        let (lo, hi) = band;
        let n = (hi - lo).max(1);
        self.band_coherence = self.coherence[lo..hi.min(self.coherence.len())]
            .iter()
            .sum::<f64>()
            / n as f64;

        // Build the control law and seed it from the sysID H.
        let setup = LawSetup {
            target_psd: &self.full_target,
            band,
            df_hz: df,
            hinv: &self.cfg.hinv,
            control_channels: self.cfg.control.channels.len(),
            call_budget_s: self.law_budget_s(),
        };
        let mut law = self
            .law_factory
            .build(&setup)
            .map_err(|e| ServiceError::Config(ConfigError::BadControl(e.to_string())))?;
        let empty: Vec<bool> = Vec::new();
        let zeros = vec![0.0; nbins];
        let seed_inputs = LoopInputs {
            target_psd: &self.full_target,
            measured_psd: &zeros,
            h_mag2: &self.h_mag2,
            coherence: &self.coherence,
            current_level_db: 0.0,
            df_hz: df,
            notched_bins: &empty,
            band,
            // The seed carries no measurement.
            dof: 0.0,
        };
        // A fresh run: nothing missed, nothing owed.
        self.law_stats = LawGuardStats::default();
        self.law_misses = 0;
        self.law_stop_due = None;
        self.schedule_complete = false;
        self.law_retired = false;
        self.law_cap_streak = vec![0; nbins];
        self.law_stats.calls += 1;
        // The seed goes through the same checks as every loop. A law that cannot
        // seed is refused like a law that cannot be built: nothing engages.
        let budget = Budget {
            clock: self.law_clock.as_ref(),
            seconds: self.law_budget_s(),
        };
        let seed = match guarded_call(law.as_mut(), budget, nbins, band, |l| l.init(&seed_inputs)) {
            Ok(seed) => seed,
            Err(miss) => {
                self.law_stats.misses += 1;
                return Err(ServiceError::Config(ConfigError::BadControl(format!(
                    "the control law could not be seeded: {}",
                    miss.words()
                ))));
            }
        };
        self.law_drive = seed.drive_psd;
        self.law_drive_level_db = 0.0;
        self.law = Some(law);

        let _ = df; // silence if the grid becomes implicit later
        self.transition(RunState::CoherenceGate);
        Ok(())
    }

    /// The legacy ABSOLUTE identification drive, V rms: `sysid_level_db` of a
    /// fixed 0.05 base over a shape whose 1-per-line form is `unit_vrms` V rms,
    /// then the operator's Vrms floor and ceiling (the ceiling applied last, so
    /// it always wins). Unchanged arithmetic from before the referenced mode.
    fn legacy_sysid_drive_vrms(&mut self, unit_vrms: f64) -> f64 {
        let base = 0.05f64; // pretest drive amplitude base (matches the demo)
        let amp = base * 10f64.powf(self.cfg.sysid_level_db / 20.0);
        let vrms = amp * unit_vrms;
        if vrms <= 0.0 {
            return vrms;
        }
        let mut out = vrms;
        if let Some(mn) = self.cfg.pretest_min_vrms {
            if out < mn {
                out = mn;
            }
        }
        if let Some(mx) = self.cfg.pretest_max_vrms {
            if out > mx {
                out = mx;
            }
        }
        if (out / vrms - 1.0).abs() > 1e-12 {
            self.log.push(EventKind::Note {
                text: format!(
                    "pretest drive scaled to Vrms bounds: {} -> {} rms",
                    vrms_words(vrms),
                    vrms_words(out)
                ),
            });
        }
        out
    }

    /// The referenced identification's drive, V rms: step the drive until the
    /// in-band rms of the control response CORRELATED WITH THE DRIVE is the
    /// reference's in-band rms plus `level_db`, within
    /// [`config::PRETEST_LEVEL_TOLERANCE_DB`]. `unit_psd` is the excitation shape
    /// at 1 V rms.
    ///
    /// THE LEVEL IS JUDGED ON THE CORRELATED RESPONSE, not the total: on a quiet
    /// profile the target can sit on the bench's noise floor, and the total rms
    /// then reads the noise whatever the drive (on the bench a -20 dB
    /// identification stopped at 100 uV with the control reading 0.030 g rms of
    /// noise against a 0.027 g target). Each step reads both
    /// ([`Self::level_step_reading`]) and logs both. A step whose uncorrelated
    /// part grows with the drive past [`config::PRETEST_UNCORRELATED_GROWTH_DB`]
    /// while it is the larger part is not noise, and from it on the search
    /// judges the total.
    ///
    /// THE FIRST PROBE is [`config::PRETEST_FIRST_PROBE_DB`] (40 dB) under the
    /// start drive (`pretest_start_vrms`, held to the ceiling), not the start
    /// drive itself: nothing is known about the article's gain before the first
    /// reading, and on the bench the start drive itself put the control 17 dB
    /// over the profile's FULL level. Each later drive is the one the last
    /// step's MEASURED gain predicts puts the response on the target,
    /// `v * target / measured` on the correlated reading, never more than 20 dB
    /// above the last drive and never above the ceiling (`pretest_max_vrms` and
    /// the test's own `drive_ceiling_vrms`, whichever is lower); on a linear
    /// article no step's correlated response passes the target by more than the
    /// level tolerance and the estimate's noise.
    ///
    /// EACH STEP WAITS OUT THE PIPELINE before it is read: after a drive change
    /// the station's output-to-input pipeline still carries the previous drive,
    /// so the step first drives [`Self::sysid_settle_frames`] frames at its new
    /// level (whole protected segments, and the rest of it from the head of
    /// the next segment when that keeps at least half the segment) and is
    /// measured on what follows: at least [`config::PRETEST_STEP_MIN_BLOCKS`]
    /// Welch blocks, in as many whole segments as that takes, with the drive
    /// paired to the response by the pipeline lag (measured on the step's own
    /// record until one step finds it decisively, the station's declared lag
    /// before that). On the bench a step read on its own segment carried the
    /// step before it, and on short frames the search settled 20 dB low.
    ///
    /// Every segment, discarded or measured, is a protected identification
    /// segment. Returns `Ok(None)` when a protection aborted the run, and
    /// [`ServiceError::SysIdLevelUnreachable`] when the ceiling cannot reach the
    /// level or the response does not settle within the probe budget.
    fn sysid_drive_for_level(
        &mut self,
        unit_psd: &[f64],
        level_db: f64,
    ) -> Result<Option<f64>, ServiceError> {
        const MAX_PROBES: usize = 16;
        const MAX_STEP_DB: f64 = 20.0;
        let tol = config::PRETEST_LEVEL_TOLERANCE_DB;
        let step = 10f64.powf(MAX_STEP_DB / 20.0);
        let (band, df) = (self.band, self.df_hz);
        let target = self.full_target_grms() * 10f64.powf(level_db / 20.0);
        let ceiling = self
            .cfg
            .pretest_max_vrms
            .unwrap_or(f64::INFINITY)
            .min(self.cfg.drive_ceiling_vrms);
        let asked = self.cfg.pretest_start_vrms.unwrap_or(ceiling * 0.01);
        if asked > ceiling {
            self.log.push(EventKind::Note {
                text: format!(
                    "identification start drive {} is over the identification's drive \
                     ceiling; it starts from the ceiling, {}",
                    vrms_words(asked),
                    vrms_words(ceiling)
                ),
            });
        }
        let start = asked.min(ceiling);
        let mut v = start * 10f64.powf(config::PRETEST_FIRST_PROBE_DB / 20.0);
        // The settle in whole discarded segments, and the rest dropped from the
        // head of the measured segment while that keeps at least half of it.
        let (settle_segments, trim) = {
            let (settle, w) = (
                self.sysid_settle_frames(),
                self.loop_cfg.window_len().max(1),
            );
            if settle % w <= w / 2 {
                (settle / w, settle % w)
            } else {
                (settle / w + 1, 0)
            }
        };
        let window = self.loop_cfg.window_len().max(1);
        let nfft = self.loop_cfg.nfft;
        // The step is measured from `measure_at` on, after its settle, on at
        // least PRETEST_STEP_MIN_BLOCKS Welch blocks.
        let measure_at = settle_segments * window + trim;
        let need = measure_at + nfft + (config::PRETEST_STEP_MIN_BLOCKS - 1) * (nfft / 2).max(1);
        let control_slots: Vec<usize> = self
            .cfg
            .control
            .indices()
            .iter()
            .map(|&idx| self.slot_of(idx).unwrap_or(0))
            .collect();
        let mut reading = LevelStep::default();
        let mut judged = 0.0f64;
        let mut probes = 0usize;
        let mut segment = 0usize;
        // The pipeline lag the steps are aligned by, once a step has measured
        // it decisively; until then the lag the station declares.
        let mut lag: Option<usize> = None;
        // The smallest part of a step's response the drive did not explain, and
        // whether the search has stopped trusting the coherence (see
        // config::PRETEST_UNCORRELATED_GROWTH_DB).
        let mut quietest = f64::INFINITY;
        let mut on_total = false;
        self.sysid_level_steps.clear();
        while probes < MAX_PROBES {
            let psd: Vec<f64> = unit_psd.iter().map(|p| p * v * v).collect();
            // The step's whole record: the settle (which carries the drive
            // before it at its head) and then at least the blocks it is
            // measured on. The stream is gapless across segments.
            let mut drive_rec: Vec<f64> = Vec::new();
            let mut comp_rec: Vec<f64> = Vec::new();
            let mut chan_rec: Vec<Vec<f64>> = vec![Vec::new(); control_slots.len()];
            let mut ran = 0usize;
            while ran <= settle_segments || drive_rec.len() < need {
                let Some((drive, seg)) = self.sysid_segment(&psd, segment)? else {
                    return Ok(None);
                };
                segment += 1;
                ran += 1;
                let r = self.composite_control_signal(&seg);
                if drive.is_empty() || r.len() != drive.len() {
                    return Err(ServiceError::Plant(format!(
                        "identification level step segment {segment} returned {} response \
                         samples against a {} sample drive",
                        r.len(),
                        drive.len()
                    )));
                }
                for (rec, &slot) in chan_rec.iter_mut().zip(control_slots.iter()) {
                    rec.extend(seg.channel(slot));
                }
                comp_rec.extend(r);
                drive_rec.extend(drive);
            }
            probes += 1;
            if lag.is_none() {
                let (l, peak_r, _) = measured_pipeline_lag(
                    &drive_rec,
                    &comp_rec,
                    self.loop_cfg.fs_hz,
                    band.1 as f64 * df,
                    window,
                    false,
                );
                if peak_r >= LAG_PEAK_FLOOR {
                    lag = Some(l);
                }
            }
            let declared = self
                .plant_loop
                .as_ref()
                .map(|p| p.pipeline_lag_frames())
                .unwrap_or(0);
            reading = self.level_step_reading(
                v,
                &drive_rec,
                &chan_rec,
                measure_at,
                lag.unwrap_or(declared),
            )?;
            self.sysid_level_steps.push(reading);
            let noise = reading.uncorrelated_rms();
            if !on_total
                && noise > reading.correlated_rms
                && noise > quietest * 10f64.powf(config::PRETEST_UNCORRELATED_GROWTH_DB / 20.0)
            {
                on_total = true;
                self.log.push(EventKind::Note {
                    text: format!(
                        "identification level step {probes}: the response the drive does not \
                         explain grew with the drive, from {} to {} rms; the level is judged \
                         on the total response from here",
                        sig3(quietest),
                        sig3(noise)
                    ),
                });
            }
            quietest = quietest.min(noise);
            judged = if on_total {
                reading.total_rms
            } else {
                reading.correlated_rms
            };
            let err_db = if judged > 0.0 && target > 0.0 {
                20.0 * (judged / target).log10()
            } else {
                f64::NEG_INFINITY
            };
            self.log.push(EventKind::Note {
                text: format!(
                    "identification level step {probes}: drive {} rms, control {} rms ({} rms \
                     correlated with the drive) against {} rms ({err_db:+.1} dB)",
                    vrms_words(v),
                    sig3(reading.total_rms),
                    sig3(reading.correlated_rms),
                    sig3(target)
                ),
            });
            if err_db.abs() <= tol {
                self.log.push(EventKind::Note {
                    text: format!(
                        "identification at {} rms: the control response is {} rms, {} rms of it \
                         correlated with the drive, {:+.1} dB against the reference \
                         ({level_db:+.1} dB asked)",
                        vrms_words(v),
                        sig3(reading.total_rms),
                        sig3(reading.correlated_rms),
                        level_db + err_db
                    ),
                });
                return Ok(Some(v));
            }
            if err_db < 0.0 && v >= ceiling * (1.0 - 1e-9) {
                break; // at the ceiling and still short: refuse
            }
            // The measured gain's prediction for the target, and never more
            // than one step above the last drive. The gain is the correlated
            // response's, so the noise does not stop the walk short. Until a
            // step has found the pipeline lag the record may be misaligned,
            // and a misaligned record reads its own drive as noise: then the
            // drive goes no more than PRETEST_UNALIGNED_STEP_DB over what the
            // total predicts, so a step cannot pass the target by much more
            // than that before the growth check above sees it.
            let mut want = if judged > 0.0 {
                v * target / judged
            } else {
                v * step
            };
            if lag.is_none() && reading.total_rms > 0.0 {
                let by_total = v * target / reading.total_rms;
                let unaligned = 10f64.powf(config::PRETEST_UNALIGNED_STEP_DB / 20.0);
                want = want.min(by_total.max(v * unaligned));
            }
            v = want.clamp(v / step, v * step).min(ceiling);
        }
        Err(ServiceError::SysIdLevelUnreachable {
            level_db,
            target_rms: target,
            reached_rms: judged,
            noise_rms: reading.uncorrelated_rms(),
            drive_vrms: v,
            ceiling_vrms: ceiling,
            probes,
        })
    }

    /// One referenced identification level step's reading at drive `v`: the
    /// control composite's in-band rms, total and correlated with the drive.
    ///
    /// The response is read from `measure_at` on (after the step's settle) and
    /// paired with the drive `lag` frames before it, the pipeline lag the
    /// identification aligns its own record by. Per control channel, the
    /// correlated PSD is the H1 coherence times the response PSD
    /// (`|H1|^2 Gxx`), composited by the run's own rule as the total is; the
    /// band's sum is then corrected for the coherence pure noise reads over
    /// the step's blocks (about `1/n` over `n` of them).
    fn level_step_reading(
        &self,
        v: f64,
        drive: &[f64],
        responses: &[Vec<f64>],
        measure_at: usize,
        lag: usize,
    ) -> Result<LevelStep, ServiceError> {
        let (band, df, nbins) = (self.band, self.df_hz, self.loop_cfg.nbins());
        let (fs, nfft) = (self.loop_cfg.fs_hz, self.loop_cfg.nfft);
        let lag = lag.min(measure_at);
        let len = drive.len();
        let n = len.saturating_sub(measure_at);
        let x = &drive[measure_at - lag..len - lag];
        let blocks = if n >= nfft {
            (n - nfft) / (nfft / 2).max(1) + 1
        } else {
            0
        };
        // The coherence pure noise reads over `blocks` Hann blocks at 50 %
        // overlap: 1 over their equivalent independent count, `blocks / (1 + 2
        // rho^2)` with rho = 1/6 the overlapped blocks' correlation.
        let bias = if blocks > 1 {
            ((1.0 + 2.0 / 36.0) / blocks as f64).min(0.5)
        } else {
            0.0
        };
        let mut total_pc = Vec::with_capacity(responses.len());
        let mut corr_pc = Vec::with_capacity(responses.len());
        for rec in responses {
            let y = &rec[measure_at.min(rec.len())..rec.len().min(len)];
            let (_f, mut psd) =
                hertzforge_dsp::spectrum::psd_welch(y, fs, nfft, self.loop_cfg.overlap);
            psd.resize(nbins, 0.0);
            let (_h, mut coh) = hertzforge_dsp::frf::h_estimate_h1_with_coherence(
                &x[..y.len().min(x.len())],
                y,
                fs,
                nfft,
            );
            coh.resize(nbins, 0.0);
            let corr: Vec<f64> = psd.iter().zip(coh.iter()).map(|(&p, &c)| p * c).collect();
            total_pc.push(psd);
            corr_pc.push(corr);
        }
        let total = Self::inband_rms(&self.composite_of(&total_pc)?, band, df);
        let raw = Self::inband_rms(&self.composite_of(&corr_pc)?, band, df);
        // The noise's coherence bias is taken off the band's sum, not line by
        // line: held at 0 per line, the lines where noise reads under its mean
        // could not cancel the lines where it reads over it.
        let corr2 = ((raw * raw - bias * total * total) / (1.0 - bias)).clamp(0.0, total * total);
        Ok(LevelStep {
            drive_vrms: v,
            total_rms: total,
            correlated_rms: corr2.sqrt(),
        })
    }

    /// Frames each identification level step drives at its new level before it
    /// is read: the station's output-to-input pipeline lag, bounded below by
    /// [`config::PRETEST_SETTLE_S`] of frames.
    ///
    /// The lag the station declares (the output lookahead plus the input's group
    /// delay, [`engine::PlantLoop::pipeline_lag_frames`]) undershoots on NI: the
    /// device and USB queues are invisible to it (declared 295 frames against
    /// 1449 measured on one chassis; 809 measured on another at 8533 Hz). The
    /// floor is the same one second the identification's lag search treats as
    /// the physical bound of a station's pipeline.
    fn sysid_settle_frames(&self) -> usize {
        let declared = self
            .plant_loop
            .as_ref()
            .map(|p| p.pipeline_lag_frames())
            .unwrap_or(0);
        let floor = (config::PRETEST_SETTLE_S * self.loop_cfg.fs_hz).ceil() as usize;
        declared.max(floor)
    }

    /// Drive ONE identification segment of `psd` under every absolute
    /// protection a control loop has (2026-11-01, bench finding 1): the
    /// drive-Vrms abort on the segment's drive, the engine's raw-ring watchdog
    /// and the service's kinematic monitor on its response, and the overload
    /// latch. `Ok(None)` means a protection aborted the run (state `Aborted`, the
    /// trip recorded); a faulted engine stop is an error, as in the control loop.
    fn sysid_segment(
        &mut self,
        psd: &[f64],
        index: usize,
    ) -> Result<Option<(Vec<f64>, engine::SegmentResult)>, ServiceError> {
        let vrms = Self::psd_vrms(psd, self.df_hz);
        if let Some(abort_v) = self.cfg.drive_abort_vrms {
            if vrms >= abort_v {
                self.abort(TripKind::DriveVrms {
                    realized_vrms: vrms,
                    limit_vrms: abort_v,
                });
                return Ok(None);
            }
        }
        let t_synth = std::time::Instant::now();
        let (mut leadin, mut drive) = self.synth_segment(psd)?;
        let synth_ms = t_synth.elapsed().as_secs_f64() * 1e3;
        if let Some(p) = self.plant_loop.as_mut() {
            p.set_drive_ramp(None); // identification records play as synthesized
        }
        // eprintln, not a log Note: in the failing case the pretest aborts on
        // segment 0, and the abort path's event tail did not carry the note
        // through. Behind the station diagnostics switch: on every segment of
        // every run it was hundreds of lines of a bench session's log.
        if engine::station_diag_enabled() {
            eprintln!(
                "pretest segment {index}: synth {synth_ms:.1} ms for {} frames (nfft {})",
                self.loop_cfg.window_len(),
                self.loop_cfg.nfft
            );
        }
        if let Some(sig) = self.cfg.drive_clip_sigma {
            Self::clip_sigma(&mut leadin, sig);
            Self::clip_sigma(&mut drive, sig);
        }
        let seg = self.run_plant_segment(leadin, drive.clone())?;
        if let Some(msg) = seg.faulted.clone() {
            return Err(ServiceError::Plant(format!(
                "pretest segment {index} faulted: {msg}"
            )));
        }
        if let Some(t) = seg.watchdog_trip {
            let ktrip = KinematicTrip {
                channel_index: t.channel_index,
                axis: format!("{:?}", t.axis),
                value: t.value,
                limit: t.limit,
                at_frame: t.at_frame,
                at_level_db: self.schedule_level_db,
                at_loop: self.loop_count,
            };
            self.abort(TripKind::from_kinematic(ktrip));
            return Ok(None);
        }
        if let Some(kin) = self.kinematic.as_mut() {
            if let Some(t) = kin.feed(&seg.interleaved) {
                let ktrip = KinematicTrip {
                    channel_index: t.channel_index,
                    axis: format!("{:?}", t.axis),
                    value: t.value,
                    limit: t.limit,
                    at_frame: t.at_frame,
                    at_level_db: self.schedule_level_db,
                    at_loop: self.loop_count,
                };
                self.abort(TripKind::from_kinematic(ktrip));
                return Ok(None);
            }
        }
        self.check_overloads(&seg);
        Ok(Some((drive, seg)))
    }

    /// A fresh kinematic monitor from the channel table, or `None` when no
    /// channel carries a limit. Built at arm for the identification and again at
    /// engage, so the control loop starts with its own settle window exactly as
    /// it did before the identification was protected.
    fn build_kinematic(&self) -> Option<KinematicMonitor> {
        let kin = KinematicMonitor::new(
            &self.table,
            self.loop_cfg.fs_hz,
            5.0, // HP corner, decade below typical bands
            1,   // sustain (spike-sensitive; the settle window suppresses derived-axis)
            5.0, // settle HP constants
        );
        kin.is_active().then_some(kin)
    }

    /// The control band's lines the law's trust gate holds, from the identification:
    /// a line whose coherence is under `trust_coherence_floor`, or with no measured
    /// gain, or (when the operator sets one, `trust_h_floor_frac` above 0) whose gain
    /// is under `trust_h_floor_frac` of the in-band peak, the law's own rule
    /// (`HinvLaw::untrusted_mask`).
    pub fn untrusted_lines(&self) -> Vec<usize> {
        let (lo, hi) = self.band;
        let hi = hi.min(self.h_mag2.len()).min(self.coherence.len());
        if lo >= hi {
            return Vec::new();
        }
        let peak = self.h_mag2[lo..hi].iter().copied().fold(0.0f64, f64::max);
        let frac = self.cfg.hinv.trust_h_floor_frac;
        let floor2 = frac * frac * peak;
        (lo..hi)
            .filter(|&k| self.is_control_line(k))
            .filter(|&k| {
                let h2 = self.h_mag2[k];
                self.coherence[k] < self.cfg.hinv.trust_coherence_floor
                    || !(h2.is_finite() && h2 > 0.0)
                    || (floor2 > 0.0 && h2 < floor2)
            })
            .collect()
    }

    /// A line the loop controls: inside the band with a reference to hold. A band-edge
    /// line whose reference is zero (below a 20 Hz profile's first breakpoint) is not
    /// one, and the trust gate's note must not count it (bench, 2026-12-02: the note
    /// named 18.8 Hz on a 20 Hz profile).
    fn is_control_line(&self, k: usize) -> bool {
        self.full_target.get(k).is_some_and(|t| *t > 0.0)
    }

    /// The control lines the trust gate holds and the control lines in the band.
    fn held_of_control_lines(&self) -> (usize, usize) {
        let (lo, hi) = self.band;
        let total = (lo..hi.min(self.h_mag2.len()))
            .filter(|&k| self.is_control_line(k))
            .count();
        (self.untrusted_lines().len(), total)
    }

    /// A log warning when the trust gate holds more than
    /// [`config::TRUST_HELD_WARNING_FRACTION`] of the band's control lines;
    /// `None` otherwise.
    fn trust_gate_warning(&self) -> Option<String> {
        let (held, total) = self.held_of_control_lines();
        if total == 0 || (held as f64) <= config::TRUST_HELD_WARNING_FRACTION * total as f64 {
            return None;
        }
        let frac = self.cfg.hinv.trust_h_floor_frac;
        let lower = if frac > 0.0 {
            format!(
                "Lower trust_h_floor_frac (now {frac:.3}) or trust_coherence (now {:.2})",
                self.cfg.hinv.trust_coherence_floor
            )
        } else {
            format!(
                "Lower trust_coherence (now {:.2})",
                self.cfg.hinv.trust_coherence_floor
            )
        };
        Some(format!(
            "warning: the trust gate will hold {held} of {total} control lines ({:.0} %) at the \
             shape of their starting drive: the run is mostly open loop, and a held line can \
             drift over the reference as well as under it. {lower}, or improve the \
             identification's coherence",
            100.0 * held as f64 / total as f64,
        ))
    }

    /// A log note naming the lines `untrusted_lines` holds, as frequency ranges;
    /// `None` when every line is trusted.
    fn untrusted_lines_note(&self) -> Option<String> {
        let held = self.untrusted_lines();
        if held.is_empty() {
            return None;
        }
        let (lo, hi) = self.band;
        let total = (lo..hi.min(self.h_mag2.len()))
            .filter(|&k| self.is_control_line(k))
            .count();
        let ranges = trust::line_ranges(&held, self.df_hz);
        let shown = ranges.len().min(8);
        let more = if ranges.len() > shown {
            format!(" and {} more ranges", ranges.len() - shown)
        } else {
            String::new()
        };
        let frac = self.cfg.hinv.trust_h_floor_frac;
        let (why, keep) = if frac > 0.0 {
            (
                format!(
                    "gain under {frac:.3} of the in-band peak, or coherence under {:.2}",
                    self.cfg.hinv.trust_coherence_floor
                ),
                "a line held for its gain keeps the shape of its starting drive for the whole \
                 run, and one held for its coherence only until the control loop measures it \
                 coherent at test level",
            )
        } else {
            (
                format!("coherence under {:.2}", self.cfg.hinv.trust_coherence_floor),
                "they keep the shape of their starting drive until the control loop measures \
                 them coherent at test level",
            )
        };
        Some(format!(
            "trust gate: {} of {total} control lines will not be corrected ({why}); {keep}: \
             {}{more}",
            held.len(),
            ranges[..shown].join(", ")
        ))
    }

    /// The coherence gate. If the band coherence is at or above the floor,
    /// engage the loop at the START level and transition `CoherenceGate -> Engaged`.
    /// If below, PARK at `CoherenceHold` (report + event, NEVER auto-raise). Returns
    /// `true` if the gate passed (engaged), `false` if it held.
    pub fn coherence_gate(&mut self) -> Result<bool, ServiceError> {
        // A protection that tripped during the identification left the run
        // Aborted with its trip: there is nothing to gate and nothing to engage.
        if matches!(self.state, RunState::Aborted) {
            return Ok(false);
        }
        if !matches!(self.state, RunState::CoherenceGate) {
            return Err(ServiceError::BadState(format!(
                "coherence_gate from {:?}",
                self.state
            )));
        }
        let passed = self.band_coherence >= self.cfg.coherence_floor;
        self.log.push(EventKind::CoherenceGate {
            band_coherence: self.band_coherence,
            floor: self.cfg.coherence_floor,
            passed,
        });
        if !passed {
            self.log.push(EventKind::Note {
                text: format!(
                    "COHERENCE GATE HOLD: band coherence {:.3} < floor {:.3}. Parked; the run \
                     will NOT auto-raise level. Operator must improve setup + retry.",
                    self.band_coherence, self.cfg.coherence_floor
                ),
            });
            self.transition(RunState::CoherenceHold);
            // The hold is unbounded: stop the device tasks so the AO cannot
            // drain-and-halt and the AI cannot overrun while parked. The next
            // segment's arm/start restarts them (see PlantLoop::suspend).
            if let Some(p) = self.plant_loop.as_mut() {
                p.suspend();
            }
            return Ok(false);
        }
        // Say before anything drives which control lines the law's trust gate will
        // never correct. Such a line keeps the shape of its starting drive for the
        // whole run, and the run said nothing about it: on a stiffness-controlled
        // shaker a gain floor relative to the in-band peak can hold the bottom of the
        // band many dB low under the line budget.
        if let Some(text) = self.untrusted_lines_note() {
            self.log.push(EventKind::Note { text });
        }
        // And WARN when that is most of the band: the run is then mostly open
        // loop, and a held line can drift over the reference as well as under
        // it (bench: a gain floor of 0.9 held 462 of 475 lines, nothing warned,
        // and the run drifted 6.9 dB high at full level until the envelope
        // tripped).
        if let Some(text) = self.trust_gate_warning() {
            self.log.push(EventKind::Note { text });
        }
        // HOLD for operator review before anything drives, unless the
        // test bypassed it. The safety gates above have already run and passed
        // - this is the deliberate stop-and-look, not a fault - so the run sits
        // at AwaitingReview until `proceed_after_review()` (or is abandoned by
        // the ordinary stop path).
        if self.review_after_sysid {
            self.log.push(EventKind::Note {
                text: "SYSID COMPLETE - holding for operator review. The FRF and \
                       coherence are final; nothing drives until Proceed. Disable \
                       'Pause after sysID for review' in Control to let a repeat \
                       test run straight through."
                    .into(),
            });
            self.transition(RunState::AwaitingReview);
            // Same as the coherence hold: an operator-length pause with the
            // tasks Running is what produced the -200279 AI overrun 11 ms
            // after Proceed (2026-08-02). Park the hardware with the run.
            if let Some(p) = self.plant_loop.as_mut() {
                p.suspend();
            }
            return Ok(false);
        }
        self.engage_at_start();
        Ok(true)
    }

    /// Engage the loop at the schedule's start level. Shared by the direct path
    /// and the post-review resume so the two cannot drift.
    fn engage_at_start(&mut self) {
        // FULL suspend/resume at the sysID -> engage seam, not just a software
        // re-prime. During the gate window (lag xcorr + H estimate + law
        // seeding) the acquisition keeps running with nobody reading: the AI
        // backlog grows by fs x gate_ms frames. Resuming lockstep then
        // consumes that backlog in a burst - the engine produces drive faster
        // than the AO drains at fs, the excess stages, and the 2048-frame
        // staging deadman (125 ms at fs 16384) trips on the first control
        // segments. Measured 2026-08-03: the mark-only variant died at every
        // block size while the boundary traces showed a healthy device
        // (space_before ~ the gap drain) - the backlog, not the AO, was the
        // killer; the 2026-08-02 fs-8192 passes simply sat under the budget.
        //
        // The stale backlog is HISTORY, not demand. Stopping the tasks
        // discards it (and the AO tail) at the driver; the next segment's
        // arm/start restarts clean - `arm()` accepts Stopped, and the cold
        // prologue loads the head of the next segment's REAL drive before
        // `start()` (the 2026-08-08 cold-start fix), so the resume plays drive from its
        // first clocked sample; what remains of the old "bounded quiet seam"
        // is only the task-restart gap itself. After a review hold `suspend()`
        // already ran at hold entry and this second call is a no-op.
        if let Some(p) = self.plant_loop.as_mut() {
            p.suspend();
        }
        // Two windows of settle: the first is the restart transient itself,
        // the second may straddle it (the estimator's overlap reaches back).
        self.engage_settle_loops = 2;
        self.control_est = None;
        self.est_loops = 0;
        self.fresh_est = None;
        // The control loop's own kinematic monitor, with its own settle window:
        // the identification's monitor saw the identification's turn-on, and the
        // engage is a task restart.
        self.kinematic = self.build_kinematic();
        // SOFT START (operator, 2026-08-03): engage `soft_start_db` below the
        // LOWEST scheduled level and walk up to the start level, so a big
        // article - a slip table especially - is taken hold of gently rather
        // than arrived at. Below `soft_start_floor_db` the envelope is judged
        // with a relaxed band (see `envelope_relax_db`); absolute protections
        // are untouched the whole way.
        let lowest = self
            .cfg
            .schedule
            .table_db
            .iter()
            .copied()
            .fold(self.cfg.schedule.start_db, f64::min);
        let soft = self.cfg.soft_start_db.max(0.0);
        if soft > 0.0 {
            let floor = lowest - soft;
            self.soft_start_floor_db = Some(floor);
            // Engage AT the floor, then ramp to the start level. The ramp rate
            // is the operator's level-ramp when they set one; otherwise a
            // deliberate default so the soft start is a RAMP, never a step.
            self.apply_level_now(floor);
            self.ramp.set(floor);
            self.level_target_db = self.cfg.schedule.start_db;
            let ramp_s = if self.cfg.level_ramp_s > f64::EPSILON {
                self.cfg.level_ramp_s
            } else {
                DEFAULT_SOFT_START_S
            };
            let rate = ((self.cfg.schedule.start_db - floor).abs() / ramp_s).max(0.1);
            self.ramp.ramp_to(self.cfg.schedule.start_db, rate);
            self.log.push(EventKind::Note {
                text: format!(
                    "SOFT START: engaging at {floor:.1} dB ({soft:.0} dB below the lowest \
                     scheduled level) and ramping to {:.1} dB over {ramp_s:.0} s; envelope \
                     enforcement relaxed by {:.0} dB until the start level is reached",
                    self.cfg.schedule.start_db, self.cfg.soft_start_relax_db
                ),
            });
        } else {
            self.soft_start_floor_db = None;
            self.set_schedule_level(self.cfg.schedule.start_db, true);
        }
        self.level_index = 0;
        self.transition(RunState::Engaged);
    }

    /// Extra dB of envelope headroom in force RIGHT NOW.
    ///
    /// Non-zero only while a soft start is still climbing to the start level.
    /// It widens the ALARM and ABORT bands; it does not touch the kinematic
    /// limits, the drive-Vrms clamp/abort or the overload latch, which judge
    /// the hardware rather than an estimate against an authored envelope.
    fn envelope_relax_db(&self) -> f64 {
        match self.soft_start_floor_db {
            Some(_) if self.schedule_level_db < self.cfg.schedule.start_db - 1e-9 => {
                self.cfg.soft_start_relax_db.max(0.0)
            }
            _ => 0.0,
        }
    }

    /// Set the SOFT-START depth in dB below the lowest scheduled level
    /// (2026-08-03). `0` disables it. Configure-time.
    pub fn set_soft_start_db(&mut self, db: f64) {
        self.cfg.soft_start_db = db.max(0.0);
    }

    /// Whether this run holds after sysID for operator review.
    pub fn review_after_sysid(&self) -> bool {
        self.review_after_sysid
    }

    /// Set the review-hold policy. Configure-time; a run already holding is
    /// released with [`Self::proceed_after_review`], never by flipping this.
    pub fn set_review_after_sysid(&mut self, on: bool) {
        self.review_after_sysid = on;
    }

    /// The sysID was reviewed and the run PROCEEDS. The log line names no sender:
    /// the host that called this logs who sent the proceed, if anyone did.
    ///
    /// Valid only from [`RunState::AwaitingReview`]; from anywhere else this is
    /// a refusal rather than a no-op, because "proceed" arriving in a state that
    /// cannot proceed means the two ends disagree about what is happening.
    pub fn proceed_after_review(&mut self) -> Result<(), ServiceError> {
        if !matches!(self.state, RunState::AwaitingReview) {
            return Err(ServiceError::BadState(format!(
                "proceed_after_review from {:?}",
                self.state
            )));
        }
        self.log.push(EventKind::Note {
            text: "the sysID review hold released; proceeding".into(),
        });
        self.engage_at_start();
        Ok(())
    }

    // --- the level ladder ------------------------------------------------------

    /// Set the schedule level (the feedforward rung). Re-targets the law's
    /// servo to `full_target_rms * 10^(level_db/20)` and its feedforward scale to match,
    /// resets the level dwell clock, logs the level change, and (for capture) opens the
    /// debounce for a new level entry.
    /// Apply a commanded level RIGHT NOW: scale the estimate, retarget the
    /// servo, restart the divergence accounting. The RAMP walks through here
    /// step by step; the bookkeeping that belongs to the operator's COMMAND
    /// (history, dwell clock, capture debounce) lives in
    /// [`Self::set_schedule_level`] and happens once per command.
    fn apply_level_now(&mut self, level_db: f64) {
        let from = self.schedule_level_db;
        self.schedule_level_db = level_db;
        let scale = 10f64.powf(level_db / 20.0);
        // The accumulated control estimate is level-proportional POWER: scale
        // it with the rung instead of letting it lag the step (an unscaled EMA
        // would read a +6 dB step as "-6 dB low" for ~1/alpha loops and feed
        // both the envelope and the law a fiction).
        if (level_db - from).abs() > 1e-12 {
            let pow_ratio = 10f64.powf((level_db - from) / 10.0);
            if let Some(est) = self.control_est.as_mut() {
                for p in est.iter_mut() {
                    *p *= pow_ratio;
                }
            }
            // The new level gets its own estimate, from its first loop at rest.
            if self.control_est.is_some() {
                self.fresh_est = Some((Vec::new(), 0));
            }
        }
        let full_rms = self.full_target_grms();
        if self.law.is_some() {
            // The drive in force, carried to the commanded level by the core. A
            // commanded step is the schedule's, not the law's: whatever the law
            // proposes is judged against this, and a law that cannot answer leaves
            // the drive here.
            let ratio = 10f64.powf((level_db - self.law_drive_level_db) / 10.0);
            let rebased: Vec<f64> = self.law_drive.iter().map(|p| p * ratio).collect();
            // Re-target the law to the scheduled rung (for the shipped law: its
            // scalar servo's target, with the feedforward scale set so the drive
            // starts at the rung and the servo trims around it). This is the ONLY
            // place the service moves the law's level.
            let cmd = LevelCommand {
                level_db,
                target_rms: full_rms * scale,
            };
            let (nbins, band) = (self.loop_cfg.nbins(), self.band);
            let budget_s = self.law_budget_s();
            let result = match self.law.as_mut() {
                Some(law) if !self.law_retired => Some(guarded_call(
                    law.as_mut(),
                    Budget {
                        clock: self.law_clock.as_ref(),
                        seconds: budget_s,
                    },
                    nbins,
                    band,
                    |l| l.retarget_level(cmd),
                )),
                _ => None,
            };
            self.law_drive = rebased;
            self.law_drive_level_db = level_db;
            match result {
                Some(Ok(out)) => {
                    self.accept_law_output(out);
                }
                Some(Err(miss)) => self.law_missed(miss),
                None => {}
            }
        }
        // The service's own consecutive-divergent-loop counter restarts with the
        // law's per-bin streaks: same rationale, one level up (see
        // `HinvLaw::retarget_level`).
        self.divergence_streak = 0;
    }

    fn set_schedule_level(&mut self, level_db: f64, auto: bool) {
        let from = self.schedule_level_db;
        self.level_target_db = level_db;
        // RAMPED when the operator configured a ramp and the loop is driving:
        // the drive WALKS to the target block by block (`ramp`), and the loop's
        // level follows at each segment boundary (see loop_tick). Instant
        // otherwise - including every non-driving state, where there is no loop
        // to walk it.
        let ramping = self.cfg.level_ramp_s > f64::EPSILON
            && matches!(self.state, RunState::Engaged | RunState::FullLevel)
            && (level_db - from).abs() > 1e-9;
        if ramping {
            let rate = ((level_db - from).abs() / self.cfg.level_ramp_s).max(0.1);
            self.ramp.ramp_to(level_db, rate);
        } else {
            self.apply_level_now(level_db);
            self.ramp.set(level_db);
        }
        self.elapsed_at_level_s = 0.0;
        self.level_history.push(LevelHistoryEntry {
            level_db,
            auto,
            at_loop: self.loop_count,
        });
        self.log.push(EventKind::LevelChange {
            from_db: from,
            to_db: level_db,
            auto,
        });
        // A new level entry starts the capture debounce: after level_settle_s of
        // settling, the AUTO capture window opens (and RESTARTS if re-entered).
        if let CaptureTrigger::AutoFirstSeconds { .. } = self.cfg.capture.trigger {
            self.level_settle_remaining_s = self.cfg.capture.level_settle_s;
            self.auto_capture_remaining_s = 0.0;
        }
    }

    /// A CONTROLLED stop: ramp the level down over `shutdown_ramp_s`, then
    /// stop. Falls back to an immediate stop when no ramp is configured or
    /// nothing is driving. Aborts NEVER come through here - a protection trip
    /// stops now, and softening it would trade the article for politeness.
    pub fn request_stop(&mut self) -> Result<(), ServiceError> {
        if matches!(self.state, RunState::Engaged | RunState::FullLevel) {
            // Idempotent: a front end may already have started the ramp-down
            // from another thread (`drive_ramp().request_stop()`), and the level
            // it started from is kept.
            if let Some(from) = self.ramp.request_stop() {
                self.level_target_db = self.ramp.target_db();
                self.log.push(EventKind::Note {
                    text: format!(
                        "controlled stop: ramping down over {:.1} s, then stopping (from {from:+.1} \
                         dB)",
                        self.cfg.shutdown_ramp_s
                    ),
                });
                return Ok(());
            }
        }
        self.stop()
    }

    /// Advance the AUTO ladder one rung if the current level's dwell has elapsed. When
    /// the last (full) rung is reached, transition `Engaged -> FullLevel`. No-op in
    /// MANUAL mode or non-Engaged states. Returns `true` if a rung advanced.
    fn maybe_advance_auto(&mut self) -> bool {
        if !matches!(self.state, RunState::Engaged)
            || !matches!(self.cfg.schedule.mode, RunMode::Auto)
        {
            return false;
        }
        // A between-rungs resume dwells at the OPERATOR's level first,
        // governed by the rung BELOW's dwell - the level they are "at" - not
        // the target rung's. The distinction bit on real hardware 2026-08-02:
        // the UI gives the FULL rung a zero dwell (its hold is the full-level
        // duration), so a resume from -2 dB consulted dwell_for(full) = 0 and
        // jumped to full level after ONE tick instead of dwelling.
        let dwell_index = if self.auto_resume_at_rung {
            self.level_index.saturating_sub(1)
        } else {
            self.level_index
        };
        let dwell = self.cfg.schedule.dwell_for(dwell_index);
        if self.elapsed_at_level_s < dwell {
            return false;
        }
        // A live MANUAL -> AUTO takeover left the level BETWEEN rungs: this
        // dwell-elapse advances TO the nearest rung above, then the
        // ladder proceeds normally.
        if self.auto_resume_at_rung {
            self.auto_resume_at_rung = false;
            let rung = self.cfg.schedule.table_db[self.level_index];
            self.set_schedule_level(rung, true);
            return true;
        }
        // Dwell elapsed: advance to the next table rung, or enter FullLevel if at the
        // top.
        if self.level_index + 1 < self.cfg.schedule.table_db.len() {
            self.level_index += 1;
            let next = self.cfg.schedule.table_db[self.level_index];
            self.set_schedule_level(next, true);
            true
        } else {
            // At the full rung: hold for the test duration.
            self.transition(RunState::FullLevel);
            self.elapsed_at_level_s = 0.0;
            false
        }
    }

    /// LIVE ladder-mode takeover, both directions (the operator's spec,
    /// 2026-08-02: "the operator needs to be able to interrupt auto to take over,
    /// and then switch back to auto if desired").
    ///
    /// **The transition is LEVEL-NEUTRAL in both directions** - taking over must
    /// never move the shaker:
    ///
    /// - `AUTO -> MANUAL`: the schedule freezes exactly where it is (the dwell
    ///   timers simply stop being consulted); the level verbs drive from here.
    /// - `MANUAL -> AUTO`: the ladder re-engages FROM THE LEVEL THE OPERATOR IS
    ///   AT - never from the top of the schedule. On a rung: that rung, dwell
    ///   restarted. Between rungs: the dwell runs at the operator's level, then
    ///   the ladder advances TO the nearest rung above (`auto_resume_at_rung`).
    ///   At or above full: FullLevel, full-duration clock restarted.
    ///
    /// Valid mid-run (Engaged / FullLevel). Outside a live run it simply records
    /// the mode for the next start (mode is test data at configure time; this
    /// keeps the two writers agreeing).
    pub fn set_run_mode(&mut self, mode: RunMode) -> Result<(), ServiceError> {
        if self.cfg.schedule.mode == mode {
            return Ok(());
        }
        if !matches!(self.state, RunState::Engaged | RunState::FullLevel) {
            // Not live: a plain configure-time mode change.
            self.cfg.schedule.mode = mode;
            self.auto_resume_at_rung = false;
            return Ok(());
        }
        match mode {
            RunMode::Manual => {
                self.cfg.schedule.mode = RunMode::Manual;
                self.auto_resume_at_rung = false;
                self.log.push(EventKind::Note {
                    text: format!(
                        "LADDER MODE auto -> manual (a mode command); holding {:.2} dB",
                        self.schedule_level_db
                    ),
                });
            }
            RunMode::Auto => {
                let table = &self.cfg.schedule.table_db;
                let full = self.cfg.schedule.full_db();
                let eps = 1e-9;
                // Nearest rung AT the current level, else the nearest rung above
                // (advance-to-rung resume). At/above full: hold full.
                let on_rung = table
                    .iter()
                    .position(|&t| (t - self.schedule_level_db).abs() < eps);
                match on_rung {
                    Some(i) => {
                        self.level_index = i;
                        self.auto_resume_at_rung = false;
                    }
                    None => match table.iter().position(|&t| t > self.schedule_level_db + eps) {
                        Some(above) => {
                            self.level_index = above;
                            self.auto_resume_at_rung = true;
                        }
                        None => {
                            // Above every rung (past full): treat as full.
                            self.level_index = table.len().saturating_sub(1);
                            self.auto_resume_at_rung = false;
                        }
                    },
                }
                self.cfg.schedule.mode = RunMode::Auto;
                // Restart the dwell (or the full-duration clock) from the
                // takeover instant - re-engaging must never inherit a stale
                // partial dwell.
                self.elapsed_at_level_s = 0.0;
                if self.schedule_level_db >= full - eps {
                    self.transition(RunState::FullLevel);
                } else {
                    self.transition(RunState::Engaged);
                }
                self.log.push(EventKind::Note {
                    text: format!(
                        "LADDER MODE manual -> auto; re-engaged at {:.2} dB (rung index {}{}), dwell restarted",
                        self.schedule_level_db,
                        self.level_index,
                        if self.auto_resume_at_rung {
                            ", advancing to the rung above on dwell elapse"
                        } else {
                            ""
                        }
                    ),
                });
            }
        }
        Ok(())
    }

    /// MANUAL: step the level by `delta_db` (the `+/- 1 dB` buttons). Clamps to
    /// the table's `[first, last]` dB range. Valid only in Engaged/FullLevel MANUAL.
    /// Returns the new level dB.
    pub fn step_level(&mut self, delta_db: f64) -> Result<f64, ServiceError> {
        if !matches!(self.cfg.schedule.mode, RunMode::Manual) {
            return Err(ServiceError::BadState(
                "step_level requires MANUAL mode".into(),
            ));
        }
        if !matches!(self.state, RunState::Engaged | RunState::FullLevel) {
            return Err(ServiceError::BadState(format!(
                "step_level from {:?}",
                self.state
            )));
        }
        let lo = *self
            .cfg
            .schedule
            .table_db
            .first()
            .unwrap_or(&self.cfg.schedule.start_db);
        let hi = self.cfg.schedule.full_db();
        // From the level last commanded, not from where a ramp has walked to: a
        // step in the soft start's climb, or a second step before the first has
        // arrived, adds to what the operator asked for.
        let target = (self.level_target_db + delta_db).clamp(lo, hi);
        self.set_schedule_level(target, false);
        // A manual step below full drops back to Engaged; at full it is FullLevel.
        if target >= hi - 1e-9 {
            self.transition(RunState::FullLevel);
        } else {
            self.transition(RunState::Engaged);
        }
        Ok(target)
    }

    /// MANUAL: jump to table level index `i` (jump-to-level from the table).
    /// Valid only in Engaged/FullLevel MANUAL. Returns the new level dB.
    pub fn jump_to_table_level(&mut self, i: usize) -> Result<f64, ServiceError> {
        if !matches!(self.cfg.schedule.mode, RunMode::Manual) {
            return Err(ServiceError::BadState(
                "jump_to_table_level requires MANUAL mode".into(),
            ));
        }
        if !matches!(self.state, RunState::Engaged | RunState::FullLevel) {
            return Err(ServiceError::BadState(format!(
                "jump_to_table_level from {:?}",
                self.state
            )));
        }
        let level = *self
            .cfg
            .schedule
            .table_db
            .get(i)
            .ok_or_else(|| ServiceError::BadState(format!("no table level {i}")))?;
        self.level_index = i;
        self.set_schedule_level(level, false);
        if level >= self.cfg.schedule.full_db() - 1e-9 {
            self.transition(RunState::FullLevel);
        } else {
            self.transition(RunState::Engaged);
        }
        Ok(level)
    }

    // --- the loop tick (closed-loop step + all protections) -------------------------

    /// Advance the closed loop one segment: synthesize the drive from the law's PSD,
    /// apply the notch ceiling (notch seam, AFTER synthesis), run one plant segment,
    /// measure + composite the control channels, call `law.iterate`, then run every
    /// protection engine. Advances the level ladder (AUTO) and the capture/save clocks.
    /// Returns `true` if the run is still running, `false` if it stopped/aborted this
    /// tick.
    ///
    /// Valid in Engaged / FullLevel. In MANUAL the caller paces the ticks; in AUTO the
    /// tick advances the ladder + the full-duration stop.
    /// Install the per-tick DISPLAY tap, so a host can stream the time
    /// domain at the ENGINE's tick rate instead of once per control segment.
    /// Safe to call before OR during a run; `None` clears it. Remembered across
    /// arm, since the plant loop is (re)built there.
    pub fn set_block_observer(&mut self, o: Option<engine::BlockObserver>) {
        self.block_observer = o.clone();
        if let Some(pl) = self.plant_loop.as_mut() {
            pl.set_block_observer(o);
        }
    }

    pub fn loop_tick(&mut self) -> Result<bool, ServiceError> {
        if !matches!(self.state, RunState::Engaged | RunState::FullLevel) {
            return Err(ServiceError::BadState(format!(
                "loop_tick from {:?}",
                self.state
            )));
        }
        // A law-fault stop owed from a level change made between loops starts
        // before anything else is synthesized.
        if let Some(reason) = self.law_stop_due.take() {
            self.stop_for_law(reason);
            if !matches!(self.state, RunState::Engaged | RunState::FullLevel) {
                return Ok(false);
            }
        }
        let nbins = self.loop_cfg.nbins();
        let band = self.band;
        let df = self.df_hz;
        // Everything from here to the next acquisition is AO-unfed.
        self.pre_segment_start = Some(std::time::Instant::now());

        // 1. The drive in force: the law's last accepted output.
        let mut drive_psd = if self.law_drive.len() == nbins {
            self.law_drive.clone()
        } else {
            vec![0.0; nbins]
        };

        // 2. Build the notch from the limit profiles (notch seam) and apply AFTER synthesis.
        let per_limit = self.limit_drive_ceilings();
        if !per_limit.is_empty() {
            self.log_limit_binding(&per_limit, &drive_psd);
        }
        let notch = self.build_notch(&per_limit);
        let notch_report: NotchReport = notch.apply(&mut drive_psd);
        self.notch_mask = notch_report.notched.clone();
        self.notch_ceiling = notch.ceiling().to_vec();
        self.last_notch_lines = notch_report.notched_lines.len();

        // 3. Drive-Vrms ceiling clamp: clamp the drive PSD so its
        //    realized Vrms does not exceed the ceiling; a hard breach beyond the abort
        //    threshold aborts. The Vrms is sqrt(sum(psd)*df) over the whole grid.
        //    The segment's drive is synthesized at the level it starts at and the
        //    level ramp scales it block by block from there, so both judge the
        //    HIGHEST level the ramp can reach in this segment (only this thread
        //    raises a target; a stop from another thread only lowers it).
        let base_db = self.schedule_level_db;
        let peak_db = self
            .ramp
            .projected(self.loop_cfg.segment_seconds())
            .max(base_db);
        let lift = 10f64.powf((peak_db - base_db) / 20.0);
        self.drive_held_at_ceiling = self.clamp_drive_vrms_at(&mut drive_psd, lift);
        let realized_vrms = Self::psd_vrms(&drive_psd, df) * lift;
        if let Some(abort_v) = self.cfg.drive_abort_vrms {
            if realized_vrms >= abort_v {
                self.abort(TripKind::DriveVrms {
                    realized_vrms,
                    limit_vrms: abort_v,
                });
                return Ok(false);
            }
        }
        self.last_drive_psd = Some(drive_psd.clone());
        // The segment's drive carried to 0 dB: what the estimates are carried
        // to before this segment's measurement is folded in.
        let level_pow = 10f64.powf(-base_db / 10.0);
        let seg_drive_ref: Vec<f64> = drive_psd.iter().map(|p| p * level_pow).collect();

        // 4. Synthesize the drive stream + run one plant segment.
        // Phase timing: synthesis is the LAST thing before acquisition
        // resumes, so it sits squarely inside the AO-unfed window.
        // LEVEL RAMP: the segment's drive is synthesized at `base_db`, and the
        // playback step scales every output block by the ramp's walk from it -
        // smooth by construction, never stepwise (a step into an armature is a
        // broadband impulse). The loop's own level follows the ramp at the end
        // of the segment.
        let t_synth = std::time::Instant::now();
        let (mut leadin, mut drive) = self.synth_segment(&drive_psd)?;
        // Sigma clip (operator "max sigma"): bound the crest factor delivered
        // to the amplifier. Applied AFTER synthesis, BEFORE the plant - the
        // clip is part of the drive the loop then measures through.
        if let Some(sig) = self.cfg.drive_clip_sigma {
            Self::clip_sigma(&mut leadin, sig);
            Self::clip_sigma(&mut drive, sig);
        }
        let drive = drive;
        if !self.frf_pairs.is_empty() || self.trust_release.pending() {
            self.last_drive_record = drive.clone();
        }
        let synth_ms = t_synth.elapsed().as_secs_f64() * 1e3;
        let t_pre = self.pre_segment_start.take();
        if let Some(p) = self.plant_loop.as_mut() {
            p.set_drive_ramp(Some((self.ramp.clone(), base_db)));
        }
        let seg = self.run_plant_segment(leadin, drive)?;
        // The level the drive reached by the end of this segment is the level
        // the loop works at from here: rescale the estimate, retarget the law.
        let end_db = self.ramp.level_db();
        let moved = (end_db - base_db).abs() > 1e-9;
        if moved {
            // The synthesis overlap still carries the end of this segment at its
            // synthesis level; the next segment is synthesized at `end_db`, so the
            // carry is brought to the level the ramp reached (without this, every
            // ramped segment boundary crossfaded in from the old level: one
            // window up to 20 dB high in the middle of a stop).
            if let Some(synth) = self.synth.as_mut() {
                synth.scale_carry(10f64.powf((end_db - base_db) / 20.0));
            }
            self.apply_level_now(end_db);
            // A segment measured while the level moved is not judged and does not
            // steer the law (below); it is folded into the estimate at the level
            // the ramp reached. It no longer CLEARS the estimate: that left the
            // first loop judged after every ramp with one loop's scatter, which at
            // two averages tripped the envelope abort (2026-11-01, finding 5).
        } else if self.soft_start_floor_db.is_some()
            && self.schedule_level_db >= self.cfg.schedule.start_db - 1e-9
        {
            // Arrived: full enforcement from here on.
            self.soft_start_floor_db = None;
            self.log.push(EventKind::Note {
                text: "soft start complete: at the start level, full envelope enforcement".into(),
            });
        }
        if let Some(t) = self.last_segment_timing.as_mut() {
            t.synth_ms = synth_ms;
            t.pre_ms = t_pre
                .map(|x| x.elapsed().as_secs_f64() * 1e3)
                .unwrap_or(f64::NAN);
        }
        // DISPLAY TAP (remote raw stream, 2026-08-01): keep the segment's
        // interleaved samples so a host can stream the real time-domain view.
        // Reused buffer; ~0.4 MB at the demo grid. Read via `last_segment()`.
        self.last_segment_interleaved.clear();
        self.last_segment_interleaved
            .extend(seg.interleaved.iter().map(|&v| v as f32));
        self.last_segment_n_ch = seg.n_ch;
        self.loop_count += 1;
        self.elapsed_at_level_s += self.loop_cfg.segment_seconds();

        // 5.0 A FAULTED engine stop is an ERROR, never a quiet segment. Previously
        //     every stop except a watchdog trip was discarded, so a segment that
        //     stalled, overran the raw ring, lost the link or underran its drive came
        //     back indistinguishable from a clean one and the control law happily fed
        //     on whatever partial response it produced.
        if let Some(msg) = seg.faulted.clone() {
            return Err(ServiceError::Plant(msg));
        }

        // 5a. The engine's RAW-RING watchdog is the PRIMARY tri-field kinematic abort
        //     (it reads the raw ring before decimation, faster than a post-segment
        //     check). If it tripped this segment, surface it as a Kinematic trip.
        if let Some(t) = seg.watchdog_trip {
            let ktrip = KinematicTrip {
                channel_index: t.channel_index,
                axis: format!("{:?}", t.axis),
                value: t.value,
                limit: t.limit,
                at_frame: t.at_frame,
                at_level_db: self.schedule_level_db,
                at_loop: self.loop_count,
            };
            self.abort(TripKind::from_kinematic(ktrip));
            return Ok(false);
        }

        // 5b. The SERVICE's post-segment kinematic monitor is the SECONDARY check over
        //     the recorded interleaved channels (same hertzforge_engine::limits tri-field,
        //     with a settle window suppressing derived-axis startup transients). It
        //     catches anything the raw-ring watchdog is not configured for.
        if let Some(kin) = self.kinematic.as_mut() {
            if let Some(t) = kin.feed(&seg.interleaved) {
                let ktrip = KinematicTrip {
                    channel_index: t.channel_index,
                    axis: format!("{:?}", t.axis),
                    value: t.value,
                    limit: t.limit,
                    at_frame: t.at_frame,
                    at_level_db: self.schedule_level_db,
                    at_loop: self.loop_count,
                };
                self.abort(TripKind::from_kinematic(ktrip));
                return Ok(false);
            }
        }

        // 6. Capture the raw interleaved chunk (never blocks - drops on a full ring).
        self.feed_capture(&seg);

        // 7. Overload proxy per channel: |eu| >= fraction * range_max
        //    latches the per-channel indicator (NOT an abort).
        self.check_overloads(&seg);

        // 7a. A controlled stop whose ramp-down has arrived stops the run at the
        //     end of this segment (the protections above judged it first).
        if self.ramp.stop_requested().is_some() && !self.ramp.moving() {
            self.stop()?;
            return Ok(false);
        }

        // 8. Measure per-channel PSDs + composite, then iterate the law.
        let per_channel = self.measure_per_channel(&seg);
        let mut raw_composite = self.composite_of(&per_channel)?;
        self.last_per_channel_psds = per_channel;
        self.last_loop_composite_psd = Some(raw_composite.clone());
        // A segment measured while the level moved holds a mixture of levels:
        // bring it to the level the ramp reached, by the drive power the ramp
        // actually applied over it (the response lags the drive by the pipeline,
        // a fraction of a segment, so this is close rather than exact).
        if moved {
            let g_end2 = 10f64.powf((end_db - base_db) / 10.0);
            let mean_g2 = seg.drive_power_gain.max(1e-12);
            let k = g_end2 / mean_g2;
            for p in raw_composite.iter_mut() {
                *p *= k;
            }
        }
        // Fold this loop's raw estimate into the ACCUMULATOR; everything
        // downstream (law, envelope, display, gRMS) consumes the accumulated
        // estimate. See the `control_est` field doc for why raw was wrong.
        // Accumulator depth from the operator's target DOF: reach
        // `control_dof` total degrees of freedom given what one loop already
        // provides (`2 x nAvg`), then convert the window count to an EMA
        // alpha. Clamped so the estimate can never be less smooth than one
        // raw loop, nor so deep that the loop stops adapting.
        let per_loop_dof = (2 * self.loop_cfg.blocks_per_window).max(1) as f64;
        let windows = (self.cfg.control_dof / per_loop_dof).clamp(1.0, 64.0);
        // WARM-UP (2026-11-01): until the accumulator holds its configured depth
        // it is a plain mean of the loops it has seen, so a young estimate's
        // degrees of freedom grow with every loop instead of staying dominated by
        // its first one (an EMA started from one raw loop keeps most of that
        // loop's scatter for many loops at a small alpha).
        let est_alpha = (2.0 / (windows + 1.0)).max(1.0 / f64::from(self.est_loops + 1));
        // The law moved the drive since the estimate's last loop: carry the
        // estimate to the drive this segment ran on first, so it averages the
        // measurement's scatter without lagging the law's own steps.
        self.carry_estimates_to_drive(&seg_drive_ref);
        let composite: Vec<f64> = match self.control_est.take() {
            Some(mut est) if est.len() == raw_composite.len() => {
                for (e, &m) in est.iter_mut().zip(raw_composite.iter()) {
                    *e += est_alpha * (m - *e);
                }
                self.est_loops = self.est_loops.saturating_add(1);
                est
            }
            _ => {
                self.est_loops = 1;
                raw_composite.clone()
            }
        };
        self.control_est = Some(composite.clone());
        self.last_composite_psd = Some(composite.clone());
        self.last_measured_grms = Some(Self::inband_rms(&composite, band, df));

        // ENGAGE SETTLE (2026-08-03). The first control windows after a task
        // restart (engage after the gate, resume after a hold) measure the
        // deliberate startup transient - the AO's zero prefill and the fresh
        // AI task's settling - not the plant. Judging them is wrong in both
        // directions: the envelope's LOW side aborts on the quiet lead-in
        // (measured on the jumper: `Envelope { abort_lines: 1, worst_db:
        // -8.37 }` at loop 1, every run), and the law would over-correct
        // upward against a PSD it is about to stop seeing. So while settling:
        // no law iteration, no envelope judgment, no divergence counting.
        // The ABSOLUTE protections stay live through the settle - kinematic
        // g limits and the drive-Vrms clamp/abort judge the hardware, not the
        // estimate, and a real overtest during settle still aborts.
        if self.engage_settle_loops > 0 {
            self.engage_settle_loops -= 1;
            self.alarm_active = false;
            // A settle window is the restart transient - folding it into the
            // accumulated control estimate would hand the first JUDGED loop an
            // estimate still mostly made of the transient. The accumulator
            // starts from the first clean window instead.
            self.control_est = None;
            self.est_loops = 0;
            self.fresh_est = None;
            // Nor does the trust gate judge a held line on it.
            self.trust_release.clear_window();
            self.advance_capture_clocks();
            return Ok(true);
        }

        // A segment measured while the level moved: folded into the estimate
        // above, but not judged and not steering the law (as before 2026-11-01;
        // only the clearing went).
        if moved {
            self.alarm_active = false;
            self.advance_capture_clocks();
            return Ok(true);
        }

        // The new level's own estimate, from its loops at rest (see `fresh_est`).
        // Retired once it holds as much as the carried estimate.
        let fresh_judged: Option<Vec<f64>> = match self.fresh_est.take() {
            Some((mut f, n)) => {
                if f.len() == raw_composite.len() {
                    let w = 1.0 / f64::from(n + 1);
                    for (e, &m) in f.iter_mut().zip(raw_composite.iter()) {
                        *e += w * (m - *e);
                    }
                } else {
                    f = raw_composite.clone();
                }
                let n = n + 1;
                let dof = per_loop_dof * f64::from(n);
                let judged = (dof >= MIN_ENVELOPE_DOF).then(|| f.clone());
                if dof < self.cfg.control_dof {
                    self.fresh_est = Some((f, n));
                }
                judged
            }
            None => None,
        };
        let est_dof = per_loop_dof * f64::from(self.est_loops);
        // What the law is told: the accumulated estimate's degrees of freedom,
        // which stop growing once the accumulator holds its configured depth.
        let law_dof = per_loop_dof * f64::from(self.est_loops).min(windows);

        // The operator's FRF pairs, measured from the SAME segment the
        // control loop just consumed - so what the pane shows and what the
        // loop acted on are the same data, not two nearby acquisitions.
        self.measure_frf_pairs(&seg);

        // The trust gate judges its held lines again at this level, and
        // releases those coherent here (see `trust`). A release reaches the law
        // through the gain and coherence below.
        if self.trust_release.pending() {
            let drive = std::mem::take(&mut self.last_drive_record);
            self.judge_trust_release(&seg, &drive);
            self.last_drive_record = drive;
        }

        let inputs = LoopInputs {
            target_psd: &self.full_target,
            measured_psd: &composite,
            h_mag2: &self.h_mag2,
            coherence: &self.coherence,
            current_level_db: self.schedule_level_db,
            df_hz: df,
            notched_bins: &self.notch_mask,
            band,
            dof: law_dof,
        };
        // The law proposes; the core disposes. A call whose output is not usable
        // leaves the drive in force exactly as it is, and is counted.
        let budget_s = self.law_budget_s();
        let result = if self.law_retired {
            None
        } else {
            let law = self
                .law
                .as_mut()
                .ok_or_else(|| ServiceError::BadState("no control law while running".into()))?;
            let budget = Budget {
                clock: self.law_clock.as_ref(),
                seconds: budget_s,
            };
            Some(guarded_call(law.as_mut(), budget, nbins, band, |l| {
                l.iterate(&inputs)
            }))
        };
        let out = match result {
            Some(Ok(out)) => Some(self.accept_law_output(out)),
            Some(Err(miss)) => {
                self.law_missed(miss);
                None
            }
            None => None,
        };

        // 9. Divergence abort (divergence caller contract): count consecutive loops with a
        //    non-empty divergent-bin set; abort at divergence_loops. Judged only on a
        //    loop whose law output was used; a miss is the law-fault count's.
        //
        //    A GUARD BAND of EDGE_GUARD_BINS on each band edge is EXCLUDED from
        //    the abort set (first full-ladder hardware run, 2026-08-01):
        //    window leakage at a band edge next to zeroed out-of-band bins makes
        //    the edge bins read ~3.5 dB low on a PERFECT wire plant, the law
        //    pushes them forever, and after `divergence_loops` the run aborts -
        //    every run, at every level. That is an estimator artifact, not a
        //    plant fault. Excluding only the outermost bin was tried first and
        //    the run still died on the SECOND bin from the edge - the leakage
        //    skirt is the analysis window's main lobe, ~2 bins wide, not one.
        //    Guard-band bins are still CONTROLLED (clamped, notched, enveloped);
        //    they just cannot be the sole reason a run dies. Divergence anywhere
        //    in the interior still aborts exactly as before.
        //
        //    The abort set is the UNION of the core's own divergent lines (lines the
        //    per-loop change cap has held back `hinv.divergence_n` loops running)
        //    and the lines the law reports. A law's report can add lines, never
        //    take the core's away: a law that reports nothing is still caught.
        if let Some(out) = out.as_ref() {
            const EDGE_GUARD_BINS: usize = 2;
            let mut divergent = vec![false; nbins];
            let divergence_n = self.cfg.hinv.divergence_n;
            for (d, &s) in divergent.iter_mut().zip(self.law_cap_streak.iter()) {
                *d = s >= divergence_n;
            }
            for &b in &out.diagnostics.divergent_bins {
                if let Some(d) = divergent.get_mut(b) {
                    *d = true;
                }
            }
            let divergent_bins: Vec<usize> = (0..nbins).filter(|&k| divergent[k]).collect();
            let interior_divergent = divergent_bins
                .iter()
                .filter(|&&b| b >= band.0 + EDGE_GUARD_BINS && b + EDGE_GUARD_BINS < band.1)
                .count();
            // Bench diagnostic, env-gated: WHICH bins are diverging, in Hz. The trip
            // record carries only a count, and an earlier false-Divergence hunt burned
            // two guesses on where the divergent bin sat; this prints the answer.
            if interior_divergent > 0 && std::env::var_os("HERTZFORGE_DIVERGE_DEBUG").is_some() {
                let hz: Vec<f64> = divergent_bins
                    .iter()
                    .map(|&b| b as f64 * self.df_hz)
                    .collect();
                eprintln!(
                    "[diverge-debug] bins {:?} = {:?} Hz (band {:?}, df {:.3})",
                    divergent_bins, hz, band, self.df_hz
                );
            }
            if interior_divergent == 0 {
                self.divergence_streak = 0;
            } else {
                self.divergence_streak += 1;
                if self.divergence_streak >= self.cfg.divergence_loops {
                    self.abort(TripKind::Divergence {
                        consecutive_loops: self.divergence_streak,
                        divergent_bins: interior_divergent,
                    });
                    return Ok(false);
                }
            }
        }

        // 10. Envelope alarm/abort: check the composite measured PSD
        //     against the frequency-domain envelope.
        if !self.check_envelope(&composite, est_dof, fresh_judged.as_deref()) {
            return Ok(false); // aborted inside check_envelope
        }

        // 10b. The law missed its limit of loops in a row: the controlled stop.
        //      The protections above judged this loop first; the ladder does not
        //      advance under a stop.
        if let Some(reason) = self.law_stop_due.take() {
            self.stop_for_law(reason);
            if !matches!(self.state, RunState::Engaged | RunState::FullLevel) {
                return Ok(false);
            }
            self.advance_capture_clocks();
            return Ok(true);
        }

        // 11. Capture/save clocks + AUTO ladder advance + full-duration stop.
        self.advance_capture_clocks();
        self.maybe_advance_auto();
        //     The end of the schedule takes the same controlled stop as an
        //     operator's Stop: the shutdown ramp, then Stopped (step 7a). With no
        //     ramp configured `request_stop` stops at once, as before.
        if matches!(self.state, RunState::FullLevel)
            && matches!(self.cfg.schedule.mode, RunMode::Auto)
            && self.elapsed_at_level_s >= self.cfg.full_level_duration_s
            && !self.schedule_complete
            && self.ramp.stop_requested().is_none()
        {
            self.schedule_complete = true;
            self.request_stop()?;
            if !matches!(self.state, RunState::Engaged | RunState::FullLevel) {
                return Ok(false);
            }
        }
        Ok(true)
    }

    /// Run the whole AUTO ladder to completion: sysID -> gate -> engage -> ladder ->
    /// full -> duration -> stop, bounded by `max_ticks` loop ticks (a safety cap).
    /// Returns the final state. If the coherence gate HOLDs, returns early parked at
    /// `CoherenceHold`. Convenience for AUTO callers / tests; MANUAL callers drive the
    /// individual steps.
    pub fn run_auto(
        &mut self,
        pretest_segments: usize,
        max_ticks: u64,
    ) -> Result<RunState, ServiceError> {
        self.assess_feasibility()?;
        // AUTO run_auto only arms the clean path; an exceedance must be handled by the
        // caller via arm_with_override before calling run_auto again from Feasibility.
        if matches!(self.state, RunState::FeasibilityBlocked) {
            return Ok(self.state);
        }
        self.arm()?;
        self.run_sysid(pretest_segments)?;
        if matches!(self.state, RunState::Aborted) {
            return Ok(self.state); // a protection tripped during identification
        }
        if !self.coherence_gate()? {
            return Ok(self.state); // parked at CoherenceHold
        }
        let mut ticks = 0u64;
        while matches!(self.state, RunState::Engaged | RunState::FullLevel) && ticks < max_ticks {
            if !self.loop_tick()? {
                break;
            }
            ticks += 1;
        }
        Ok(self.state)
    }

    // --- protection helpers ---------------------------------------------------------

    /// Each limit profile's drive-PSD ceiling, in `limit_profiles` order (`None`
    /// for a profile off the run's grid). A profile's response ceiling is mapped
    /// through ITS OWN channel's `|H|^2` from the drive, as identified, so the
    /// notch holds the limited channel at its ceiling whatever the controls read.
    /// Lines where that channel has no measured gain, or (when the operator sets
    /// a trust gain floor) a gain under that floor of its own in-band peak, are not
    /// limited (the drive cannot move them there).
    fn limit_drive_ceilings(&self) -> Vec<Option<NotchSet>> {
        let nbins = self.loop_cfg.nbins();
        self.cfg
            .limit_profiles
            .iter()
            .map(|profile| {
                if profile.resp_ceiling.len() != nbins {
                    return None; // grid mismatch: skip (logged at config time in a real UI)
                }
                let gain = self
                    .channel_gain(profile.channel_index)
                    .filter(|g| g.len() == nbins)
                    .unwrap_or(&self.h_mag2);
                let h_floor = self.cfg.hinv.trust_h_floor_frac.powi(2)
                    * gain[self.band.0..self.band.1.min(gain.len())]
                        .iter()
                        .copied()
                        .fold(0.0f64, f64::max);
                let mut one = NotchSet::unlimited(nbins);
                // Response and Force notch identically.
                one.add_channel_ceiling(&profile.resp_ceiling, gain, h_floor)
                    .ok()?;
                Some(one)
            })
            .collect()
    }

    /// Build the drive-PSD notch from the configured limit profiles (notch seam):
    /// each profile's own ceiling (see [`Self::limit_drive_ceilings`]); the
    /// tightest per bin wins. An empty profile set yields an unlimited notch.
    fn build_notch(&self, per_limit: &[Option<NotchSet>]) -> NotchSet {
        let mut notch = NotchSet::unlimited(self.loop_cfg.nbins());
        for one in per_limit.iter().flatten() {
            let _ = notch.set_drive_ceiling(one.ceiling());
        }
        notch
    }

    /// Log when a limit starts holding the drive down and when it lets go: the
    /// channel, the lines it holds and the deepest cut under the drive the
    /// control asked for. Said on a change, not every loop.
    fn log_limit_binding(&mut self, per_limit: &[Option<NotchSet>], wanted: &[f64]) {
        if self.limit_binding.len() != per_limit.len() {
            self.limit_binding = vec![0; per_limit.len()];
        }
        for (i, one) in per_limit.iter().enumerate() {
            let (mut lines, mut worst_db) = (0usize, 0.0f64);
            if let Some(one) = one {
                for (&c, &d) in one.ceiling().iter().zip(wanted.iter()) {
                    if d > c && d > 0.0 {
                        lines += 1;
                        let depth = 10.0 * (c.max(1e-300) / d).log10();
                        worst_db = worst_db.min(depth);
                    }
                }
            }
            let was = self.limit_binding[i];
            self.limit_binding[i] = lines;
            let channel = self.cfg.limit_profiles[i].channel_index;
            if was == 0 && lines > 0 {
                self.log.push(EventKind::Note {
                    text: format!(
                        "limit on channel {channel} binds: the drive is held down on {lines} \
                         lines, at most {:.1} dB under what the control asked for",
                        -worst_db
                    ),
                });
            } else if was > 0 && lines == 0 {
                self.log.push(EventKind::Note {
                    text: format!("limit on channel {channel} released: no line held down"),
                });
            }
        }
    }

    /// Clamp the drive PSD so its realized Vrms does not exceed the ceiling.
    /// Scales the whole PSD down uniformly if over-ceiling (a per-bin clamp would distort
    /// the shape; a uniform scale preserves it, which is the physical drive-limit
    /// behavior).
    /// Returns whether the ceiling acted.
    fn clamp_drive_vrms_at(&self, drive_psd: &mut [f64], lift: f64) -> bool {
        let vrms = Self::psd_vrms(drive_psd, self.df_hz) * lift.max(1.0);
        let ceiling = self.cfg.drive_ceiling_vrms;
        if vrms > ceiling && vrms > 0.0 {
            let scale2 = (ceiling / vrms).powi(2);
            for p in drive_psd.iter_mut() {
                *p *= scale2;
            }
            return true;
        }
        false
    }

    /// The ceiling to name on an envelope trip: the drive ceiling when it held
    /// the drive down on the loop that tripped.
    fn ceiling_held_vrms(&self) -> Option<f64> {
        self.drive_held_at_ceiling
            .then_some(self.cfg.drive_ceiling_vrms)
    }

    /// Check the composite measured PSD against the frequency-domain envelope. An
    /// ALARM breach is surfaced (event + indicator); an ABORT breach stops immediately.
    /// Returns `false` if it aborted.
    ///
    /// The envelope is built from the FULL (0 dB) reference, but the run measures at the
    /// CURRENT scheduled level. So the measured PSD is normalized UP to the full-level
    /// frame (`measured / level_scale^2`) before the check - i.e. the alarm/abort bands
    /// track the scheduled level, which is the standard random-controller behavior (a
    /// -12 dB engage does not spuriously breach the -3 dB abort floor of the full
    /// envelope). At full level the scale is 1 and this is a no-op.
    ///
    /// `composite` is the carried estimate, judged (alarm and abort) once it rests
    /// on [`MIN_ENVELOPE_DOF`] (`est_dof`). `fresh`, when given, is the new level's
    /// own estimate (already at the floor); it is judged for the ABORT only, so a
    /// real excursion at a new level aborts as soon as it did when every level
    /// change restarted the estimate (2026-11-01, finding 5).
    fn check_envelope(&mut self, composite: &[f64], est_dof: f64, fresh: Option<&[f64]>) -> bool {
        if self.envelope.is_none() {
            self.alarm_active = false;
            return true;
        }
        if est_dof >= MIN_ENVELOPE_DOF {
            let Some(report) = self.envelope_report(composite) else {
                return true;
            };
            // A line past the abort band is also outside the alarm band. The envelope
            // files it under `abort_bins` only, so the alarm counts both: under the
            // line budget a line past the abort band is still a line out of
            // tolerance, and it must show in the alarm, its count and its worst
            // value (Mixed Mode counts the same way). Without this, lines held past
            // the abort band under the budget showed nowhere.
            self.last_alarm_lines = report.alarm_bins.len() + report.abort_bins.len();
            self.last_abort_lines = report.abort_bins.len();
            // The abort fires at the operator's line budget (`max_lines_out`),
            // not on the first breached bin: per-line Welch scatter at small nAvg
            // statistically breaches a -6 dB floor on a perfect plant (see the
            // config field's doc for the 2026-08-03 measurement). Below the
            // budget, breaches ride the ALARM indicator instead.
            if report.abort_bins.len() >= self.cfg.max_lines_out.max(1) {
                let worst = report.worst_abort_db.unwrap_or(0.0);
                self.trip_judged_psd = Some(composite.to_vec());
                self.abort(TripKind::Envelope {
                    abort_lines: report.abort_bins.len(),
                    worst_db: worst,
                    ceiling_held_vrms: self.ceiling_held_vrms(),
                });
                return false;
            }
            let out_of_alarm = report.alarmed() || report.aborted();
            self.alarm_active = out_of_alarm;
            if out_of_alarm {
                // The worst of every line outside the alarm band, abort-band lines
                // included.
                let worst = match (report.worst_alarm_db, report.worst_abort_db) {
                    (Some(a), Some(b)) => Some(if b.abs() >= a.abs() { b } else { a }),
                    (a, b) => a.or(b),
                };
                self.log.push(EventKind::EnvelopeAlarm {
                    lines: self.last_alarm_lines,
                    worst_db: worst.unwrap_or(0.0),
                });
            }
        } else {
            // Too few degrees of freedom to tell a line out of band from scatter.
            self.alarm_active = false;
            self.last_alarm_lines = 0;
            self.last_abort_lines = 0;
        }
        if let Some(f) = fresh {
            if let Some(report) = self.envelope_report(f) {
                if report.abort_bins.len() >= self.cfg.max_lines_out.max(1) {
                    let worst = report.worst_abort_db.unwrap_or(0.0);
                    self.last_abort_lines = report.abort_bins.len();
                    self.trip_judged_psd = Some(f.to_vec());
                    self.abort(TripKind::Envelope {
                        abort_lines: report.abort_bins.len(),
                        worst_db: worst,
                        ceiling_held_vrms: self.ceiling_held_vrms(),
                    });
                    return false;
                }
            }
        }
        true
    }

    /// The envelope with its LOW side lowered on the lines a limit holds down:
    /// on each line the notch clamped last loop, the target becomes what the
    /// clamped drive gives the composite (`|H_c|^2` times the ceiling, at the
    /// scheduled level) when that is under the reference, and the alarm and abort
    /// floors move down by the same ratio. The high side is untouched. `None`
    /// when no line is held down (judge the authored envelope).
    fn notch_lowered_envelope(&self, env: &Envelope, inv_level2: f64) -> Option<Envelope> {
        if !self.notch_mask.iter().any(|&b| b) {
            return None;
        }
        let mut out = env.clone();
        for (k, &held) in self.notch_mask.iter().enumerate() {
            if !held {
                continue;
            }
            let (Some(&c), Some(&g), Some(&r)) = (
                self.notch_ceiling.get(k),
                self.h_mag2.get(k),
                env.reference.psd.get(k),
            ) else {
                continue;
            };
            if !(c.is_finite() && r > 0.0) {
                continue;
            }
            let lowered = g * c * inv_level2;
            if lowered < r {
                let f = (lowered / r).max(0.0);
                out.alarm_lo[k] *= f;
                out.abort_lo[k] *= f;
            }
        }
        Some(out)
    }

    /// The envelope's judgment of `composite` at the scheduled level, with the
    /// soft-start relaxation in force (see [`Self::check_envelope`]) and the low
    /// side following an active limit's notch (see
    /// [`Self::notch_lowered_envelope`]).
    fn envelope_report(&self, composite: &[f64]) -> Option<hertzforge_breakpoints::EnvelopeReport> {
        let env = self.envelope.as_ref()?;
        let level_scale2 = 10f64.powf(self.schedule_level_db / 10.0);
        let inv = if level_scale2 > 0.0 {
            1.0 / level_scale2
        } else {
            1.0
        };
        let lowered = self.notch_lowered_envelope(env, inv);
        let env = lowered.as_ref().unwrap_or(env);
        let normalized: Vec<f64> = composite.iter().map(|&p| p * inv).collect();
        let measured = LineSpectrum {
            f0_hz: 0.0,
            df_hz: self.df_hz,
            psd: normalized,
        };
        // Soft-start relaxation: widen the authored bands while the run is
        // still climbing to the start level (see `envelope_relax_db`).
        let relax = self.envelope_relax_db();
        Some(if relax > 0.0 {
            let scale = 10f64.powf(relax / 10.0);
            let widened: Vec<f64> = measured.psd.iter().map(|&p| p / scale).collect();
            let lo = LineSpectrum {
                f0_hz: measured.f0_hz,
                df_hz: measured.df_hz,
                psd: measured.psd.iter().map(|&p| p * scale).collect(),
            };
            // Judge BOTH directions with the band widened by `relax`: a line is
            // only out if it is out even after the allowance.
            let hi_rep = env.check(&LineSpectrum {
                f0_hz: measured.f0_hz,
                df_hz: measured.df_hz,
                psd: widened,
            });
            let lo_rep = env.check(&lo);
            // Keep a breach only where it survives in the direction it claims.
            let mut r = env.check(&measured);
            r.alarm_bins
                .retain(|&b| hi_rep.alarm_bins.contains(&b) || lo_rep.alarm_bins.contains(&b));
            r.abort_bins
                .retain(|&b| hi_rep.abort_bins.contains(&b) || lo_rep.abort_bins.contains(&b));
            r
        } else {
            env.check(&measured)
        })
    }

    /// Overload proxy per channel: if any raw sample on a channel reaches
    /// `fraction * range_max` in EU, latch that channel's indicator. NOT an abort.
    ///
    /// The station's own report feeds the same indicator: every backend checks
    /// its inputs in software against each channel's configured range
    /// (`Backend::input_overloads`, 98 %), which on the NI 9234 is the only
    /// overload check there is (the driver's flag is unsupported there).
    fn check_overloads(&mut self, seg: &engine::SegmentResult) {
        let station = self
            .plant_loop
            .as_mut()
            .map(|p| p.input_overloads())
            .unwrap_or_default();
        for (slot, latch) in self.overloads.iter_mut().enumerate() {
            if !latch.latched && station.get(slot).copied().unwrap_or(false) {
                latch.latched = true;
                self.log.push(EventKind::OverloadLatch {
                    channel_index: latch.channel_index,
                });
            }
        }
        let frac = self.cfg.overload_fraction;
        // The interleave order matches the enabled-non-drive channel order the latches
        // were built in.
        let n_ch = seg.n_ch;
        if n_ch == 0 {
            return;
        }
        let frames = seg.interleaved.len() / n_ch;
        for (slot, latch) in self.overloads.iter_mut().enumerate() {
            if latch.latched || slot >= n_ch {
                continue;
            }
            let threshold = frac * latch.range_max;
            let mut hit = false;
            for f in 0..frames {
                if seg.interleaved[f * n_ch + slot].abs() >= threshold {
                    hit = true;
                    break;
                }
            }
            if hit {
                latch.latched = true;
                self.log.push(EventKind::OverloadLatch {
                    channel_index: latch.channel_index,
                });
            }
        }
    }

    // --- the control law's output: used, or held and counted -----------------------

    /// The time budget of one law call, seconds: `law_guards.budget_fraction` of
    /// the acquisition time one loop measures (its segment).
    fn law_budget_s(&self) -> f64 {
        self.cfg.law_guards.budget_fraction * self.loop_cfg.segment_seconds()
    }

    /// A law output that passed the checks becomes the drive in force, through
    /// the per-loop change cap: each in-band line may move at most
    /// [`RandomTestConfig::law_change_cap_db`] from the drive in force (which a
    /// commanded level change has already carried to the new level, so a
    /// commanded step is never clamped). Lines the cap holds back extend their
    /// streak toward the core's divergence count; lines it leaves alone reset it.
    /// Returns the output as used (capped).
    fn accept_law_output(&mut self, mut out: LoopOutputs) -> LoopOutputs {
        self.law_stats.calls += 1;
        self.law_misses = 0;
        let cap_db = self.cfg.law_change_cap_db();
        let capped = guard::cap_change(&mut out.drive_psd, &self.law_drive, self.band, cap_db);
        self.law_stats.peak_change_db = self.law_stats.peak_change_db.max(capped.peak_db);
        self.law_stats.capped_lines += capped.bound.len() as u64;
        let n = out.drive_psd.len();
        if self.law_cap_streak.len() != n {
            self.law_cap_streak = vec![0; n];
        }
        let mut held = vec![false; n];
        for &k in &capped.bound {
            held[k] = true;
        }
        let (lo, hi) = (self.band.0.min(n), self.band.1.min(n));
        for (streak, &h) in self.law_cap_streak[lo..hi].iter_mut().zip(&held[lo..hi]) {
            *streak = if h { streak.saturating_add(1) } else { 0 };
        }
        self.law_drive = out.drive_psd.clone();
        out
    }

    /// A law call whose output was not used. The drive in force stays as it is;
    /// the miss is logged and counted, and at `law_guards.max_misses` in a row the
    /// controlled stop is owed.
    fn law_missed(&mut self, miss: Miss) {
        self.law_stats.calls += 1;
        self.law_stats.misses += 1;
        self.law_misses = self.law_misses.saturating_add(1);
        self.log.push(EventKind::Note {
            text: format!(
                "The control law's output was not used: {}. The drive in force is held.",
                miss.words()
            ),
        });
        if self.law_misses >= self.cfg.law_guards.max_misses && self.law_stop_due.is_none() {
            self.law_stop_due = Some(miss.reason);
        }
    }

    /// Stop the run because the law stopped producing a usable drive: record the
    /// trip, retire the law, and take the SAME ramped controlled stop an operator
    /// stop takes (the drive in force is sound, so this is not an abort).
    fn stop_for_law(&mut self, reason: LawFaultReason) {
        if self.law_retired {
            return;
        }
        self.law_retired = true;
        let consecutive = self.law_misses;
        let record = TripRecord {
            kind: TripKind::LawFault {
                reason,
                consecutive,
            },
            at_level_db: self.schedule_level_db,
            at_loop: self.loop_count,
        };
        self.log.push(EventKind::Trip {
            record: record.clone(),
        });
        self.log.push(EventKind::Note {
            text: format!(
                "The control law did not produce a usable drive for {consecutive} {} in a row; \
                 the run is stopping.",
                if consecutive == 1 { "loop" } else { "loops" }
            ),
        });
        self.trip = Some(record);
        let _ = self.request_stop();
    }

    /// Latch an abort: record the trip, stop the plant, transition to Aborted, and stop
    /// any capture. The single abort path for every protection engine.
    fn abort(&mut self, kind: TripKind) {
        let record = TripRecord {
            kind,
            at_level_db: self.schedule_level_db,
            at_loop: self.loop_count,
        };
        self.log.push(EventKind::Trip {
            record: record.clone(),
        });
        self.trip = Some(record);
        // Best-effort: stop capture (flush the sidecar) and transition.
        let _ = self.stop_capture_inner();
        self.transition(RunState::Aborted);
    }

    /// The control loop DIED on an engine/backend fault.
    ///
    /// Before this existed, a loop-thread fault logged a warning and exited -
    /// and `module_state` stayed `Engaged` for the rest of the session. Nothing
    /// drove, nothing streamed, and the wire said the run was fine: "engaged
    /// with no data" is indistinguishable from "engaged and quiet", which is
    /// exactly how the 2026-08-02 dead-stream run reached the operator as a
    /// mystery instead of a fault banner. A run that has stopped driving must
    /// never be able to report that it is driving.
    ///
    /// This is the terminal transition for that path: the fault text goes into
    /// the event log, the device tasks are parked (the loop is not coming
    /// back), and the state becomes `Aborted` so every consumer - status wire,
    /// run-end banner, report - sees the run END with a reason.
    pub fn fault_from_loop(&mut self, detail: &str) {
        self.log.push(EventKind::Note {
            text: format!("LOOP FAULT (terminal): {detail}"),
        });
        if let Some(p) = self.plant_loop.as_mut() {
            p.suspend();
        }
        let _ = self.stop_capture_inner();
        self.transition(RunState::Aborted);
    }

    // --- capture (capture rules + periodic save) ------------------------------------

    /// Start streaming telemetry capture to `data_root/<run_name>/` (or the first
    /// free `<run_name>-<n>`; the folder used is returned). Logs
    /// the start. Manual/EntireTest callers use this directly; AUTO opens/closes it
    /// automatically on the debounced level-entry windows.
    pub fn start_capture(&mut self, run_name: &str) -> Result<PathBuf, ServiceError> {
        if let Some(sink) = self.capture.as_ref() {
            return Ok(sink.run_dir().to_path_buf());
        }
        let n_ch = self
            .plant_loop
            .as_ref()
            .map(|p| p.n_input_channels())
            .unwrap_or(1);
        // Record at the ACTUAL plant/telemetry rate so the sidecar matches the frames
        // on disk. (Was CaptureConfig::decimated(n_ch), which mislabeled these 8192 Hz
        // plant frames as 5120 Hz / decimation 13 - flagged during the recorder work.
        // The sink does not decimate; declare truth.)
        let cfg = CaptureConfig::at_rate(n_ch, self.loop_cfg.fs_hz);
        let settings_json =
            serde_json::to_string(&self.report_settings()).unwrap_or_else(|_| "{}".into());
        let sink = CaptureSink::start(
            &self.data_root,
            run_name,
            cfg,
            self.table.clone(),
            settings_json,
        )
        .map_err(|e| ServiceError::Io(e.to_string()))?;
        let run_dir = sink.run_dir().to_path_buf();
        self.log.push(EventKind::CaptureStart {
            run_dir: run_dir.display().to_string(),
            trigger: format!("{:?}", self.cfg.capture.trigger),
        });
        self.capture = Some(sink);
        Ok(run_dir)
    }

    /// Stop the capture, flush the sidecar, and log the drop count. No-op if not
    /// capturing.
    pub fn stop_capture(&mut self) -> Result<(), ServiceError> {
        self.stop_capture_inner()
    }

    fn stop_capture_inner(&mut self) -> Result<(), ServiceError> {
        if let Some(sink) = self.capture.take() {
            let sidecar = sink.finish().map_err(|e| ServiceError::Io(e.to_string()))?;
            self.log.push(EventKind::CaptureStop {
                chunks_written: sidecar.chunks_written,
                dropped: sidecar.chunks_dropped,
            });
        }
        Ok(())
    }

    /// Feed the raw interleaved chunk into an active capture (drops on a full ring).
    fn feed_capture(&mut self, seg: &engine::SegmentResult) {
        if let Some(sink) = self.capture.as_ref() {
            let frames = seg.interleaved.len().checked_div(seg.n_ch).unwrap_or(0);
            let samples: Vec<f32> = seg.interleaved.iter().map(|&v| v as f32).collect();
            sink.push(&samples, frames);
        }
    }

    /// Advance the capture debounce + AUTO window + the periodic-save clock.
    fn advance_capture_clocks(&mut self) {
        let dt = self.loop_cfg.segment_seconds();
        // Periodic snapshot save.
        if let Some(interval) = self.cfg.capture.periodic_save_s {
            if interval > 0.0 {
                self.since_last_snapshot_s += dt;
                if self.since_last_snapshot_s >= interval {
                    self.since_last_snapshot_s = 0.0;
                    let _ = self.save_snapshot(Vec::new());
                }
            }
        }
        // AUTO first-N-seconds capture window: debounce the level entry, then open a
        // window for n_s; a re-entry RESTARTS it (handled in set_schedule_level).
        if let CaptureTrigger::AutoFirstSeconds { n_s } = self.cfg.capture.trigger {
            if self.level_settle_remaining_s > 0.0 {
                self.level_settle_remaining_s -= dt;
                if self.level_settle_remaining_s <= 0.0 {
                    // Settled: open the window (start a fresh capture for this level).
                    self.level_settle_remaining_s = 0.0;
                    self.auto_capture_remaining_s = n_s;
                    let run_name = format!(
                        "auto_level_{:+.0}dB_loop{}",
                        self.schedule_level_db, self.loop_count
                    );
                    // Close any prior AUTO window before opening the new one (a re-entry
                    // RESTARTS: finish the previous file, open a fresh one).
                    let _ = self.stop_capture_inner();
                    let _ = self.start_capture(&run_name);
                }
            } else if self.auto_capture_remaining_s > 0.0 {
                self.auto_capture_remaining_s -= dt;
                if self.auto_capture_remaining_s <= 0.0 {
                    self.auto_capture_remaining_s = 0.0;
                    let _ = self.stop_capture_inner();
                }
            }
        }
    }

    /// Save a periodic snapshot bundle: the current composite/per-channel/
    /// drive PSDs + level + H/coherence + notch/envelope state, plus the caller's marks.
    /// Written into the capture run folder (or `data_root/snapshots`).
    pub fn save_snapshot(&mut self, marks: Vec<Mark>) -> Result<PathBuf, ServiceError> {
        let unix_secs = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|d| d.as_secs())
            .unwrap_or(0);
        let run_dir = self
            .capture
            .as_ref()
            .map(|s| s.run_dir().to_path_buf())
            .unwrap_or_else(|| self.data_root.join("snapshots"));
        let settings_json =
            serde_json::to_string(&self.report_settings()).unwrap_or_else(|_| "{}".into());
        let payload = RandomSnapshotPayload {
            composite_psd: self.last_composite_psd.clone().unwrap_or_default(),
            per_channel_psds: self.last_per_channel_psds.clone(),
            drive_psd: self.last_drive_psd.clone().unwrap_or_default(),
            level_db: self.schedule_level_db,
            h_mag2: self.h_mag2.clone(),
            coherence: self.coherence.clone(),
            notch_lines: self.last_notch_lines,
            alarm_lines: self.last_alarm_lines,
            abort_lines: self.last_abort_lines,
            df_hz: self.df_hz,
        };
        let snapshot = Snapshot {
            unix_secs,
            settings_json,
            marks,
            payload,
        };
        let path =
            save_snapshot(&run_dir, &snapshot).map_err(|e| ServiceError::Io(e.to_string()))?;
        self.log.push(EventKind::Snapshot {
            path: path.display().to_string(),
        });
        Ok(path)
    }

    // --- stop -----------------------------------------------------------------------

    /// Clean stop: finish any capture, transition to Stopped (unless already Aborted).
    pub fn stop(&mut self) -> Result<(), ServiceError> {
        let _ = self.stop_capture_inner();
        if self.state != RunState::Aborted {
            self.transition(RunState::Stopped);
        }
        Ok(())
    }

    // --- measurement + composite ----------------------------------------------------

    /// Measure every requested FRF pair from this segment.
    ///
    /// Uses the SAME estimator sysID uses, so a drive-referenced pair and the
    /// sysID FRF are the same quantity measured at different times rather than
    /// two different definitions of `H`.
    fn measure_frf_pairs(&mut self, seg: &engine::SegmentResult) {
        if self.frf_pairs.is_empty() {
            self.frf_results.clear();
            return;
        }
        let nfft = self.loop_cfg.nfft;
        let fs = self.loop_cfg.fs_hz;
        let lag = self.sysid_lag_frames;
        let drive = self.last_drive_record.clone();
        let mut out = Vec::with_capacity(self.frf_pairs.len());
        for p in &self.frf_pairs {
            let resp = seg.channel(p.response_slot);
            // The REFERENCE: an acquired channel, or the synthesized drive.
            let (mut r, mut y) = match p.reference_slot {
                Some(slot) => (seg.channel(slot), resp),
                None => (drive.clone(), resp),
            };
            // Lag alignment applies ONLY to a drive reference: the
            // drive leads the response by the device queue, but two ACQUIRED
            // channels share one clock and shifting either would manufacture a
            // phase error out of nothing - and phase is exactly what this pair
            // exists to report.
            if p.reference_slot.is_none() && lag > 0 && lag < y.len() {
                y.drain(..lag);
                r.truncate(y.len());
            }
            let n = r.len().min(y.len());
            if n < nfft {
                out.push(FrfPairResult::default());
                continue;
            }
            r.truncate(n);
            y.truncate(n);
            let (h, coh) = hertzforge_dsp::frf::h_estimate_hv_with_coherence(&r, &y, fs, nfft);
            out.push(FrfPairResult {
                mag: h
                    .iter()
                    .map(|&(re, im)| (re * re + im * im).sqrt())
                    .collect(),
                phase: h.iter().map(|&(re, im)| im.atan2(re)).collect(),
                coherence: coh,
            });
        }
        self.frf_results = out;
    }

    /// The requested pairs (order matches [`Self::frf_results`]).
    pub fn frf_pairs(&self) -> &[FrfPairReq] {
        &self.frf_pairs
    }

    /// Last loop's per-pair FRF results.
    pub fn frf_results(&self) -> &[FrfPairResult] {
        &self.frf_results
    }

    /// Replace the requested FRF pairs. Configure-time.
    pub fn set_frf_pairs(&mut self, pairs: Vec<FrfPairReq>) {
        self.frf_pairs = pairs;
        self.frf_results.clear();
    }

    /// Clamp `drive` to `+/- sigma x its own RMS` (the standard random-drive
    /// sigma clip). A clipped sample is a deliberate crest-factor bound, not
    /// an error - the loop measures THROUGH the clip, so the small spectral
    /// distortion it introduces is inside the control path, not hidden.
    fn clip_sigma(drive: &mut [f64], sigma: f64) {
        // `<= 0.0 || is_nan()` so a NaN sigma still leaves the drive unclipped (the
        // hertzforge-breakpoints convention for clippy neg_cmp_op_on_partial_ord).
        if drive.is_empty() || sigma <= 0.0 || sigma.is_nan() {
            return;
        }
        let rms = (drive.iter().map(|x| x * x).sum::<f64>() / drive.len() as f64).sqrt();
        if rms <= 0.0 {
            return;
        }
        let lim = sigma * rms;
        for x in drive.iter_mut() {
            *x = x.clamp(-lim, lim);
        }
    }

    /// Synthesize one drive segment from a drive PSD via the persistent COLA synth.
    fn synth_segment(&mut self, psd: &[f64]) -> Result<(Vec<f64>, Vec<f64>), ServiceError> {
        // A COLD output (segment 0, resume after a hold) gets a
        // LEAD-IN of real drive so its first clocked sample is drive, not
        // silence. The lead-in is synthesized BEFORE the record, deliberately:
        // it is then the STREAM HEAD, so the COLA startup ramp (segment 0's
        // fresh synth) lands at the absolute start of the wire - exactly where
        // the old silence-then-ramp put it - and the RECORD stays ramp-free
        // and full-length. The lead-in is NOT part of the paired record; the
        // measured sysID lag absorbs it exactly as it absorbed the silence.
        let leadin_want = self
            .plant_loop
            .as_ref()
            .map(|p| p.cold_leadin_frames())
            .unwrap_or(0);
        let synth = self
            .synth
            .as_mut()
            .ok_or_else(|| ServiceError::BadState("no drive synth (not armed)".into()))?;
        let leadin = if leadin_want > 0 {
            synth.leadin(leadin_want, psd)
        } else {
            Vec::new()
        };
        Ok((leadin, synth.segment(psd)))
    }

    /// Run one plant segment through the persistent loop.
    fn run_plant_segment(
        &mut self,
        leadin: Vec<f64>,
        drive: Vec<f64>,
    ) -> Result<engine::SegmentResult, ServiceError> {
        self.plant_loop
            .as_ref()
            .ok_or_else(|| ServiceError::BadState("no plant loop (not armed)".into()))?;
        // MEASUREMENT: the two candidate producers of the measured
        // per-segment drive dropout, timed at their source.
        //  * `gap_ms` = the INTER-SEGMENT window - wall-clock from the previous
        //    segment's last acquired frame to this segment's first. Nothing
        //    writes AO during it (control DSP + synthesis), so if it exceeds
        //    the committed AO queue the output starves.
        //  * `zero_filled` = frames driven as literal zero because the tick
        //    budget outran the synthesized record (engine.rs `unwrap_or(0.0)`).
        // Exactly one of these should account for the measured ~30-45 ms.
        let gap_ms = self
            .last_segment_end
            .map(|t| t.elapsed().as_secs_f64() * 1e3)
            .unwrap_or(f64::NAN);
        let plant_loop = self.plant_loop.as_mut().expect("checked above");
        let started = std::time::Instant::now();
        let seg = plant_loop.run_segment(leadin, drive);
        let ran_ms = started.elapsed().as_secs_f64() * 1e3;
        self.last_segment_end = Some(std::time::Instant::now());
        if !seg.driver_warnings.is_empty() {
            self.last_driver_warnings = seg.driver_warnings.clone();
        }
        self.last_boundary = plant_loop.last_boundary();
        self.last_segment_timing = Some(SegmentTiming {
            gap_ms,
            ran_ms,
            zero_filled: seg.zero_filled,
            zero_ms: seg.zero_filled as f64 / self.loop_cfg.fs_hz.max(1.0) * 1e3,
            synth_ms: f64::NAN,
            pre_ms: f64::NAN,
        });
        Ok(seg)
    }

    /// The control interleave slot for a channel index (position among enabled non-drive
    /// channels). `None` if the channel is not an enabled input.
    ///
    /// A drive row is an OUTPUT and has no place in the acquired frame. This used
    /// to count an enabled drive row as a slot, so an input listed after a drive
    /// row read its neighbour's samples (found by the control service, which
    /// worked around it by handing the controller its table with drive rows
    /// last; the engine's watchdog had the same defect and was fixed 2026-07-16).
    fn slot_of(&self, channel_index: u32) -> Option<usize> {
        let mut slot = 0usize;
        for ch in &self.table.channels {
            if !ch.enabled || ch.role == ChannelRole::Drive {
                continue;
            }
            if ch.index == channel_index {
                return Some(slot);
            }
            slot += 1;
        }
        None
    }

    /// The channels the identification measures its own transfer function to:
    /// the controls in order, then each limit channel that is not a control.
    fn identified_channels(&self) -> Vec<u32> {
        let mut out = self.cfg.control.indices();
        for p in &self.cfg.limit_profiles {
            if !out.contains(&p.channel_index) {
                out.push(p.channel_index);
            }
        }
        out
    }

    /// One identified channel's own `|H|^2` from the drive (empty before an
    /// identification, or for a channel it did not measure).
    fn channel_gain(&self, channel_index: u32) -> Option<&[f64]> {
        self.channel_h_mag2
            .iter()
            .find(|(i, _)| *i == channel_index)
            .map(|(_, m)| m.as_slice())
    }

    /// A representative control SIGNAL (time domain), used only to measure the
    /// pipeline lag and check the record length: for a single control channel,
    /// that channel's response; for multiple, their per-sample mean. The
    /// transfer function itself is built per channel (see
    /// [`composite_identification`]).
    fn composite_control_signal(&self, seg: &engine::SegmentResult) -> Vec<f64> {
        let indices = self.cfg.control.indices();
        let slots: Vec<usize> = indices.iter().filter_map(|&i| self.slot_of(i)).collect();
        if slots.is_empty() {
            return seg.channel(0);
        }
        if slots.len() == 1 {
            return seg.channel(slots[0]);
        }
        let n_ch = seg.n_ch;
        let frames = seg.interleaved.len().checked_div(n_ch).unwrap_or(0);
        (0..frames)
            .map(|f| {
                let sum: f64 = slots
                    .iter()
                    .map(|&s| seg.interleaved.get(f * n_ch + s).copied().unwrap_or(0.0))
                    .sum();
                sum / slots.len() as f64
            })
            .collect()
    }

    /// Measure each control channel's PSD (Welch) over its recorded response.
    fn measure_per_channel(&self, seg: &engine::SegmentResult) -> Vec<Vec<f64>> {
        let nbins = self.loop_cfg.nbins();
        self.cfg
            .control
            .indices()
            .iter()
            .map(|&idx| {
                let slot = self.slot_of(idx).unwrap_or(0);
                let signal = seg.channel(slot);
                let (_f, mut psd) = hertzforge_dsp::spectrum::psd_welch(
                    &signal,
                    self.loop_cfg.fs_hz,
                    self.loop_cfg.nfft,
                    self.loop_cfg.overlap,
                );
                if psd.len() < nbins {
                    psd.resize(nbins, 0.0);
                }
                psd.truncate(nbins);
                psd
            })
            .collect()
    }

    /// Composite the per-channel PSDs (weights + mode).
    fn composite_of(&self, per_channel: &[Vec<f64>]) -> Result<Vec<f64>, ServiceError> {
        composite_psd(
            per_channel,
            &self.cfg.control.weights(),
            self.cfg.control.mode,
        )
        .map_err(|e| ServiceError::Config(ConfigError::BadControl(e.to_string())))
    }

    // --- report + status ------------------------------------------------------------

    /// The report settings digest.
    fn report_settings(&self) -> RunSettings {
        RunSettings {
            df_hz: self.cfg.df_hz,
            lines: self.cfg.lines,
            control_indices: self.cfg.control.indices(),
            control_weights: self.cfg.control.weights(),
            composite_mode: CompositeModeRecord::from(self.cfg.control.mode),
            alarm_db: self.cfg.alarm_db,
            abort_db: self.cfg.abort_db,
            mode: self.cfg.schedule.mode,
            start_db: self.cfg.schedule.start_db,
            table_db: self.cfg.schedule.table_db.clone(),
            sysid_level_db: self.cfg.sysid_level_db,
            coherence_floor: self.cfg.coherence_floor,
            full_level_duration_s: self.cfg.full_level_duration_s,
            drive_ceiling_vrms: self.cfg.drive_ceiling_vrms,
            drive_abort_vrms: self.cfg.drive_abort_vrms,
            divergence_loops: self.cfg.divergence_loops,
            overload_fraction: self.cfg.overload_fraction,
            hinv: self.cfg.hinv.clone(),
            law_guards: self.cfg.law_guards.clone(),
        }
    }

    /// Assemble the serde-serializable [`ReportData`].
    pub fn report_data(&self) -> ReportData {
        let channels: Vec<ChannelRow> = self
            .table
            .channels
            .iter()
            .filter(|c| c.enabled)
            .map(|c| ChannelRow {
                index: c.index,
                role: format!("{:?}", c.role),
                units: units_label(&c.units),
                range_max: c.range_max,
                abort_accel_g: c.abort.accel_g,
                abort_velocity_ips: c.abort.velocity_ips,
                abort_displacement_mil: c.abort.displacement_mil,
            })
            .collect();

        let limit_profiles: Vec<LimitProfileRow> = self
            .cfg
            .limit_profiles
            .iter()
            .map(|p| LimitProfileRow {
                channel_index: p.channel_index,
                kind: p.kind,
                limited_lines: p.resp_ceiling.iter().filter(|&&c| c.is_finite()).count(),
            })
            .collect();

        let to_line = |psd: &Option<Vec<f64>>| -> Option<LineSpectrum> {
            psd.as_ref().map(|p| LineSpectrum {
                f0_hz: 0.0,
                df_hz: self.df_hz,
                psd: p.clone(),
            })
        };
        let per_channel_lines: Vec<LineSpectrum> = self
            .last_per_channel_psds
            .iter()
            .map(|p| LineSpectrum {
                f0_hz: 0.0,
                df_hz: self.df_hz,
                psd: p.clone(),
            })
            .collect();

        ReportData {
            settings: self.report_settings(),
            channels,
            reference_grms: self.reference_grms,
            limit_profiles,
            feasibility: self.feasibility.clone(),
            level_history: self.level_history.clone(),
            event_log: self.log.clone(),
            final_composite_psd: to_line(&self.last_composite_psd),
            final_per_channel_psds: per_channel_lines,
            final_drive_psd: to_line(&self.last_drive_psd),
            // DISPLAY reference: the whole authored profile, not the
            // control-band-restricted target (see `display_target`). The
            // daemon's spectra_batch scales THIS into the reference + alarm +
            // abort traces, so the bands now span the operator's test band
            // instead of stopping a bin or two inside it.
            target_psd: self.display_target.clone(),
            final_notch_lines: self.last_notch_lines,
            final_alarm_lines: self.last_alarm_lines,
            final_abort_lines: self.last_abort_lines,
            overload_latches: self
                .overloads
                .iter()
                .map(|o| (o.channel_index, o.latched))
                .collect(),
            trip: self.trip.clone(),
            band_coherence: self.band_coherence,
            metadata: self.cfg.metadata.clone(),
            honesty: Honesty::default(),
        }
    }

    /// The live status snapshot for the UI (the status surface).
    /// The last loop's interleaved response segment `(samples, n_ch, fs_hz)`,
    /// or `None` before the first loop. Display-grade tap; see the field doc.
    /// The realized plant sample rate (Hz) the loop is running at - what the
    /// display tap needs to stamp its time base before a segment completes.
    /// The per-bin ordinary-coherence curve from the last sysID (empty before
    /// one has run). For the operator's post-sysID review (2026-08-03): the
    /// hold is only useful if the FRF and coherence are LOOKABLE-AT.
    pub fn coherence_curve(&self) -> &[f64] {
        &self.coherence
    }

    /// The per-bin `|H|^2` curve from the last sysID (empty before one has
    /// run). Companion to [`Self::coherence_curve`].
    pub fn frf_mag2(&self) -> &[f64] {
        &self.h_mag2
    }

    /// The complex FRF from the last sysID, drive to composite control response,
    /// per bin (empty before one has run): the H1 estimate of
    /// `hertzforge_dsp::frf::h_estimate_h1_with_coherence`, `H = Gxy/Gxx`, whose
    /// magnitude is `|Gxy|/Gxx` and whose phase is that of `Y/X` (a delay lags).
    /// [`Self::frf_mag2`] is its squared magnitude, the `|H|^2` the control law
    /// is seeded from. For the run's record; control reads `frf_mag2` only.
    pub fn frf_complex(&self) -> &[(f64, f64)] {
        &self.h_complex
    }

    /// The pipeline lag the last sysID measured between the drive and the
    /// response, frames (0 before one has run, and when no lag was found).
    pub fn sysid_lag_frames(&self) -> usize {
        self.sysid_lag_frames
    }

    /// The referenced identification's level steps, `(drive V rms, control
    /// response in-band rms)` in the order they ran; empty before one has run
    /// and for the absolute identification level. The rms is the total response;
    /// [`Self::identification_level_readings`] has the part correlated with the
    /// drive as well.
    pub fn identification_level_steps(&self) -> Vec<(f64, f64)> {
        self.sysid_level_steps
            .iter()
            .map(|r| (r.drive_vrms, r.total_rms))
            .collect()
    }

    /// The referenced identification's level steps with both readings, in the
    /// order they ran; empty before one has run and for the absolute
    /// identification level.
    pub fn identification_level_readings(&self) -> &[LevelStep] {
        &self.sysid_level_steps
    }

    pub fn loop_fs_hz(&self) -> f64 {
        self.loop_cfg.fs_hz
    }

    pub fn last_segment(&self) -> Option<(&[f32], usize, f64)> {
        if self.last_segment_interleaved.is_empty() || self.last_segment_n_ch == 0 {
            return None;
        }
        Some((
            &self.last_segment_interleaved,
            self.last_segment_n_ch,
            self.loop_cfg.fs_hz,
        ))
    }

    pub fn status(&self) -> Status {
        let target_scale = 10f64.powf(self.schedule_level_db / 20.0);
        let target_grms = self.full_target_grms() * target_scale;
        let remaining = self.remaining_at_level_s();
        Status {
            state: self.state,
            current_level_db: self.schedule_level_db,
            target_grms,
            measured_grms: self.last_measured_grms,
            overload_latches: self
                .overloads
                .iter()
                .map(|o| (o.channel_index, o.latched))
                .collect(),
            alarm_active: self.alarm_active,
            abort_active: matches!(self.state, RunState::Aborted),
            notch_active_lines: self.last_notch_lines,
            band_coherence: self.band_coherence,
            capturing: self.capture.is_some(),
            elapsed_at_level_s: self.elapsed_at_level_s,
            remaining_at_level_s: remaining,
            run_mode: self.cfg.schedule.mode,
        }
    }

    /// Seconds remaining at the current level (dwell in AUTO Engaged; full duration in
    /// AUTO FullLevel; `None` in MANUAL / non-timed states).
    fn remaining_at_level_s(&self) -> Option<f64> {
        if !matches!(self.cfg.schedule.mode, RunMode::Auto) {
            return None;
        }
        match self.state {
            RunState::Engaged => {
                let dwell = self.cfg.schedule.dwell_for(self.level_index);
                Some((dwell - self.elapsed_at_level_s).max(0.0))
            }
            RunState::FullLevel => {
                Some((self.cfg.full_level_duration_s - self.elapsed_at_level_s).max(0.0))
            }
            _ => None,
        }
    }

    /// Carry the accumulated estimates (`control_est` and the level's own
    /// `fresh_est`) to the drive the next measured segment ran on, `drive_ref`
    /// (per line, carried to 0 dB), and record it as the estimates' drive.
    ///
    /// Why: the estimate is an average over many loops (at 4 averages a loop
    /// and 120 DOF, about 15), and the law steps the drive every loop on it. An
    /// average that only learned of a step from the loops measured after it
    /// told the law, for about `1/alpha` loops, that its last steps had not
    /// happened; the law took them again, and the level overshot and rang
    /// (measured on a shaker at 4 s loops: +2.5 dB in 16 s while the estimate
    /// read about -0.5 dB, then -4 dB). The response a line gets is its drive
    /// times its gain plus the part not driven, so the coherent fraction of
    /// the estimate (the identification's coherence) moves with the drive
    /// ratio and the rest is left. A level change is carried the same way in
    /// [`Self::apply_level_now`]; the drive here is at 0 dB so it is not
    /// carried twice. The average still holds every loop's measurement at the
    /// same weight, so its scatter is what it was.
    fn carry_estimates_to_drive(&mut self, drive_ref: &[f64]) {
        if let Some(prev) = self.est_drive.as_ref() {
            if prev.len() == drive_ref.len() {
                let coherence = &self.coherence;
                let carry = |k: usize| -> f64 {
                    let (old, new) = (prev[k], drive_ref[k]);
                    if !(old > 0.0 && new > 0.0 && old.is_finite() && new.is_finite()) {
                        return 1.0;
                    }
                    let r = (new / old).clamp(1e-4, 1e4);
                    let c = coherence.get(k).copied().unwrap_or(0.0);
                    let c = if c.is_finite() {
                        c.clamp(0.0, 1.0)
                    } else {
                        0.0
                    };
                    c * r + (1.0 - c)
                };
                if let Some(est) = self.control_est.as_mut() {
                    if est.len() == drive_ref.len() {
                        for (k, p) in est.iter_mut().enumerate() {
                            *p *= carry(k);
                        }
                    }
                }
                if let Some((f, _)) = self.fresh_est.as_mut() {
                    if f.len() == drive_ref.len() {
                        for (k, p) in f.iter_mut().enumerate() {
                            *p *= carry(k);
                        }
                    }
                }
            }
        }
        self.est_drive = Some(drive_ref.to_vec());
    }

    // --- small math helpers ---------------------------------------------------------

    /// In-band RMS (g) of a PSD over `band = [lo,hi)`: `sqrt(sum_band psd * df)`.
    fn inband_rms(psd: &[f64], band: (usize, usize), df_hz: f64) -> f64 {
        let (lo, hi) = band;
        let hi = hi.min(psd.len());
        if lo >= hi {
            return 0.0;
        }
        (psd[lo..hi].iter().sum::<f64>() * df_hz).max(0.0).sqrt()
    }

    /// Whole-grid Vrms of a drive PSD: `sqrt(sum psd * df)`.
    fn psd_vrms(psd: &[f64], df_hz: f64) -> f64 {
        (psd.iter().filter(|&&p| p > 0.0).sum::<f64>() * df_hz)
            .max(0.0)
            .sqrt()
    }
}

/// Human unit label for the report.
fn units_label(u: &Units) -> String {
    match u {
        Units::AccelG => "g".into(),
        Units::VelocityIps => "in/s".into(),
        Units::DisplacementMil => "mil".into(),
        Units::ForceLbf => "lbf".into(),
        Units::VoltageV => "V".into(),
        Units::Custom(s) => s.clone(),
    }
}

// Bridge: TripKind::from a KinematicTrip (kept here so report.rs need not know engine).
impl TripKind {
    fn from_kinematic(t: KinematicTrip) -> Self {
        TripKind::Kinematic {
            channel_index: t.channel_index,
            axis: t.axis,
            value: t.value,
            limit: t.limit,
            at_frame: t.at_frame,
        }
    }
}

// Re-export the report/config surface at the service module root for ergonomic paths.
pub use config::{ControlChannel, ControlSet, LimitProfile, MetaField};
pub use report::{Event as ReportEvent, EventKind as ReportEventKind};

/// A drive in volts for a message, three significant figures in the unit that
/// keeps it readable: `"1.50 V"`, `"50.0 mV"`, `"15.0 uV"`. The bench drives
/// from tens of microvolts to volts, and a fixed number of decimals in volts
/// printed every drive under half a millivolt as `0.000 V`.
pub fn vrms_words(v: f64) -> String {
    let a = v.abs();
    let (x, unit) = if a >= 1.0 || a == 0.0 || !a.is_finite() {
        (v, "V")
    } else if a >= 1e-3 {
        (v * 1e3, "mV")
    } else if a >= 1e-6 {
        (v * 1e6, "uV")
    } else {
        (v * 1e9, "nV")
    };
    format!("{} {unit}", sig3(x))
}

/// `x` to three significant figures, in plain decimal: `"200"`, `"50.0"`,
/// `"0.0141"`.
pub fn sig3(x: f64) -> String {
    if x == 0.0 || !x.is_finite() {
        return format!("{x}");
    }
    let mag = x.abs().log10().floor() as i32;
    let decimals = (2 - mag).max(0) as usize;
    // Rounding can carry into the next decade (999.6 -> 1000): print that at
    // the next decade's decimals.
    let s = format!("{x:.decimals$}");
    let digits = s.trim_start_matches('-').replace('.', "");
    if digits.trim_start_matches('0').len() > 3 && decimals > 0 {
        let d = decimals - 1;
        return format!("{x:.d$}");
    }
    s
}

/// The ENGINE table Random hands `PlantLoop::open`: the operator table plus a
/// synthetic Drive row when it carries none - the same pattern the recorder uses,
/// needed here for the same reason. `Backend::configure` REPLACES the backend's
/// assignments from the table it is handed; a drive-less table wipes the
/// factory-derived AO, so the NI backend builds no AO task, derives no clock
/// routing, and the clock resolves Unknown - the arm gate then refuses a pair
/// the proven set covers. Found on the first real-chassis Random arm
/// (2026-07-30); invisible on NI-SIM because its pass condition was
/// non-convergence, which a driveless run also satisfies.
/// One channel's identification from the drive: its complex `H` and coherence.
type ChannelEstimate = (Vec<(f64, f64)>, Vec<f64>);

/// The composite identification: complex `H`, `|H|^2` and coherence.
type CompositeEstimate = (Vec<(f64, f64)>, Vec<f64>, Vec<f64>);

/// The identification's composite transfer function from each control's own
/// `(H, coherence)` estimate, built by the rule the loop composites the control
/// PSDs with ([`composite_psd`], same weights and mode). The drive is common to
/// every control, so control `i`'s PSD is `|H_i|^2` times the drive's and the
/// composite's gain `|H_c|^2` is the composite of the `|H_i|^2`:
/// `sum_i w_i |H_i|^2` (weights as shares of their sum) for the weighted
/// average, the smallest or largest `w_i / w_max * |H_i|^2` for min and max.
///
/// The phase and the coherence on each line are the channel that line's
/// composite rests on: the one min or max picks, or for the weighted average the
/// largest weighted contribution, with the coherence the coherent share of the
/// weighted power (`sum w_i g_i |H_i|^2 / sum w_i |H_i|^2`). One control returns
/// its own estimate unchanged.
fn composite_identification(
    per_channel: &[ChannelEstimate],
    weights: &[f64],
    mode: CompositeMode,
) -> Result<CompositeEstimate, ServiceError> {
    if per_channel.len() == 1 {
        let (h, coh) = &per_channel[0];
        let mag2 = h.iter().map(|&(re, im)| re * re + im * im).collect();
        return Ok((h.clone(), mag2, coh.clone()));
    }
    let n = per_channel.iter().map(|(h, _)| h.len()).min().unwrap_or(0);
    let mags: Vec<Vec<f64>> = per_channel
        .iter()
        .map(|(h, _)| h[..n].iter().map(|&(re, im)| re * re + im * im).collect())
        .collect();
    let mag2 = composite_psd(&mags, weights, mode)
        .map_err(|e| ServiceError::Config(ConfigError::BadControl(e.to_string())))?;
    let wsum: f64 = weights.iter().sum();
    let wmax = weights.iter().copied().fold(f64::NEG_INFINITY, f64::max);
    let mut h = Vec::with_capacity(n);
    let mut coh = Vec::with_capacity(n);
    for k in 0..n {
        let weighted = |i: usize| match mode {
            CompositeMode::WeightedAvg => weights[i] / wsum * mags[i][k],
            CompositeMode::Min | CompositeMode::Max => weights[i] / wmax * mags[i][k],
        };
        let pick = (0..mags.len())
            .reduce(|a, b| {
                let (va, vb) = (weighted(a), weighted(b));
                let b_wins = match mode {
                    CompositeMode::Min => vb < va,
                    CompositeMode::WeightedAvg | CompositeMode::Max => vb > va,
                };
                if b_wins {
                    b
                } else {
                    a
                }
            })
            .unwrap_or(0);
        let (re, im) = per_channel[pick].0[k];
        let m = (re * re + im * im).sqrt();
        let target = mag2[k].max(0.0).sqrt();
        h.push(if m > 0.0 {
            (re / m * target, im / m * target)
        } else {
            (target, 0.0)
        });
        let g = |i: usize| per_channel[i].1.get(k).copied().unwrap_or(0.0);
        coh.push(match mode {
            CompositeMode::WeightedAvg => {
                let total: f64 = (0..mags.len()).map(weighted).sum();
                if total > 0.0 {
                    (0..mags.len()).map(|i| g(i) * weighted(i)).sum::<f64>() / total
                } else {
                    g(pick)
                }
            }
            CompositeMode::Min | CompositeMode::Max => g(pick),
        });
    }
    Ok((h, mag2, coh))
}

fn engine_table_with_drive(table: &ChannelTable) -> ChannelTable {
    let mut engine_table = table.clone();
    if !engine_table
        .channels
        .iter()
        .any(|c| c.enabled && c.role == hertzforge_channel_table::ChannelRole::Drive)
    {
        let idx = engine_table
            .channels
            .iter()
            .map(|c| c.index)
            .max()
            .unwrap_or(0)
            + 1;
        let mut drive = hertzforge_channel_table::Channel::new(idx);
        drive.role = hertzforge_channel_table::ChannelRole::Drive;
        engine_table.channels.push(drive);
    }
    engine_table
}

/// The normalized correlation peak [`measured_pipeline_lag`] must reach for its
/// lag to be trusted.
const LAG_PEAK_FLOOR: f64 = 0.2;

/// One referenced identification level step's reading.
#[derive(Debug, Clone, Copy, Default, PartialEq)]
pub struct LevelStep {
    /// The step's drive, V rms.
    pub drive_vrms: f64,
    /// The control response's in-band rms (EU), all of it.
    pub total_rms: f64,
    /// The in-band rms (EU) of the part of the control response correlated with
    /// the drive: per line, the coherence times the response PSD.
    pub correlated_rms: f64,
}

impl LevelStep {
    /// The in-band rms of the part of the response the drive does not explain.
    pub fn uncorrelated_rms(&self) -> f64 {
        (self.total_rms.powi(2) - self.correlated_rms.powi(2))
            .max(0.0)
            .sqrt()
    }
}

/// The drive->response pipeline lag, measured by cross-correlation.
///
/// Returns the lag (frames) of the dominant correlation peak, or 0 when no peak
/// stands out: `0` means "align nothing", which leaves a genuinely incoherent
/// path to fail the gate honestly. The threshold is deliberately modest
/// (normalized |r| >= 0.2): a real wired path peaks far above it (~0.8 on the
/// cDAQ jumper), and a noise floor sits far below (~0.02).
///
/// BOUNDED, not exhaustive (2026-08-03). The original correlated the WHOLE
/// record at every candidate lag - O(len^2 / 3), which at a 32k-sample record
/// put ~3e8 multiplies inside the sysID -> engage window. That compute sits
/// between the last pretest drive and the first control drive, when nothing
/// feeds the AO; long enough and the output drains past its lookahead, halts,
/// and the first control segment dies on the staging deadman - a
/// gate-compute starvation. The peak does not need the whole record to be
/// decisive: a fixed window of drive against a coarse-then-refined lag ladder
/// finds the same peak in ~1% of the work, and the cost no longer scales with
/// the record squared.
fn measured_pipeline_lag(
    drive: &[f64],
    resp: &[f64],
    fs_hz: f64,
    band_hi_hz: f64,
    segment_frames: usize,
    scan_on_failure: bool,
) -> (usize, f64, usize) {
    let len = drive.len().min(resp.len());
    if len < 64 {
        return (0, 0.0, 0);
    }
    // The pipeline lag is set by the DEVICE queue (frames_per_tick x lookahead)
    // - measured 1449 frames at fs 8192 - and NOT by the analysis block, so one
    // second of frames is generous headroom at any nPts. Scaling this with the
    // segment was tried on 2026-08-03 and made things WORSE: the op budget
    // below then divided the correlation window down to 763 samples (47 ms),
    // too short to correlate 20-2000 Hz noise at all. Range is physical; the
    // WINDOW is what buys estimate quality and must not be traded for range.
    let _ = segment_frames;
    let phys_cap = fs_hz.max(1.0) as usize;
    // The |xcorr| main lobe of band-limited noise is ~fs / (2 * band_hi) frames
    // wide. The coarse stride must stay inside it or the pass can step over the
    // true peak entirely; half the lobe width gives margin.
    let lobe = (fs_hz / (2.0 * band_hi_hz.max(1.0))).max(2.0) as usize;
    let stride = (lobe / 2).max(1);
    // Correlation window: sized against a fixed op budget so a narrow lobe
    // (many coarse evaluations) trades window length rather than blowing the
    // budget. sqrt(w) is the peak-to-floor ratio; even the floor of this range
    // (~2048) keeps a wired path's ~0.8 peak far above the 0.2 threshold.
    let max_lag_wanted = phys_cap.min(len.saturating_sub(64));
    let evals = (max_lag_wanted / stride).max(1);
    let w = (100_000_000usize / evals).clamp(256, 8192).min(len / 2);
    let max_lag = max_lag_wanted.min(len - w);
    if max_lag == 0 {
        return (0, 0.0, 0);
    }
    // SKIP THE SYNTHESIS RAMP. COLA overlap-add is only complete after one
    // HOP, so the head of the drive record is a partial sum - and the
    // correlation window used to start at sample 0. At nfft 8192 the hop is
    // 4096 and an 8192-sample window mostly cleared it; at nfft 32768 the hop
    // is 16384 and the window sat ENTIRELY inside the ramp. Measured on the
    // chassis 2026-08-03: nfft 8192 found lag 1577 at peak |r| 0.851, while
    // nfft 32768 - same window, same range, same stride - found nothing at
    // |r| 0.117, below the 0.2 trust threshold, so alignment stayed off and
    // band coherence read 0.088-0.15 on a jumpered wire.
    let skip = segment_frames
        .min(len.saturating_sub(w + max_lag))
        .min(len / 4);
    let drive = &drive[skip..];
    let resp = &resp[skip..];
    let len = drive.len().min(resp.len());
    if len < w + max_lag {
        return (0, 0.0, 0);
    }
    let d_rms = (drive[..w].iter().map(|x| x * x).sum::<f64>() / w as f64).sqrt();
    let r_rms = (resp.iter().map(|x| x * x).sum::<f64>() / len as f64).sqrt();
    if d_rms <= 0.0 || r_rms <= 0.0 {
        return (0, 0.0, 0);
    }
    let score = |lag: usize| -> f64 {
        let mut acc = 0.0;
        for i in 0..w {
            acc += drive[i] * resp[i + lag];
        }
        ((acc / w as f64) / (d_rms * r_rms)).abs()
    };
    let mut best = (0usize, 0.0f64);
    let mut lag = 0usize;
    while lag < max_lag {
        let r = score(lag);
        if r > best.1 {
            best = (lag, r);
        }
        lag += stride;
    }
    // Refine around the coarse winner at single-frame resolution.
    if stride > 1 {
        let lo = best.0.saturating_sub(stride);
        let hi = (best.0 + stride).min(max_lag);
        for lag in lo..hi {
            let r = score(lag);
            if r > best.1 {
                best = (lag, r);
            }
        }
    }
    let searched = (max_lag / stride.max(1)).max(1);
    // INSTRUMENTATION (temporary). The bounded search above covers one
    // second of frames and finds nothing at nfft 32768 on a jumpered wire. The
    // bounded result cannot distinguish "the peak is past the range" from "these
    // two records never correspond" - so scan the WHOLE record coarsely, with a
    // short window, and print where the correlation actually lives. This check
    // can fail in both directions, which is the point: a peak past 8533 frames
    // indicts the range, and a flat curve across the entire record indicts the
    // pairing itself.
    // Gated on FAILURE, deliberately. The scan is ~400M multiply-accumulates at
    // a large record - real time on the box - and a healthy sysID has no use
    // for it. A FAILED one has nothing better to spend that time on, and the
    // alternative (rebuild with instrumentation, redeploy, re-run) costs the
    // next person an hour to learn what this prints for free.
    if scan_on_failure && best.1 < LAG_PEAK_FLOOR {
        let dw = 2048usize.min(len / 4);
        if dw >= 256 {
            let dr = (drive[..dw].iter().map(|x| x * x).sum::<f64>() / dw as f64).sqrt();
            let full = len.saturating_sub(dw);
            let dscore = |lag: usize| -> f64 {
                let mut acc = 0.0;
                for i in 0..dw {
                    acc += drive[i] * resp[i + lag];
                }
                ((acc / dw as f64) / (dr * r_rms)).abs()
            };
            let mut top = [(0usize, 0.0f64); 3];
            let dstride = stride.max(1);
            let mut lag = 0usize;
            while lag < full {
                let r = dscore(lag);
                if r > top[2].1 {
                    top[2] = (lag, r);
                    top.sort_by(|a, b| b.1.total_cmp(&a.1));
                }
                lag += dstride;
            }
            eprintln!(
                "sysID alignment FAILED - full-record scan: len {len} skip {skip} \
                 w {dw} stride {dstride} top3 lag/r = {}/{:.3}, {}/{:.3}, {}/{:.3} \
                 (a strong peak here means the bounded search range is too small; \
                 a flat curve means the two records do not correspond at all, \
                 which is a pairing or truncation fault, not an alignment one)",
                top[0].0, top[0].1, top[1].0, top[1].1, top[2].0, top[2].1
            );
        }
    }
    if best.1 >= LAG_PEAK_FLOOR {
        (best.0, best.1, searched)
    } else {
        (0, best.1, searched)
    }
}

#[cfg(test)]
mod engine_table_tests {
    use super::*;
    use hertzforge_channel_table::{Channel, ChannelRole, ChannelTable};

    #[test]
    fn a_driveless_table_gains_exactly_one_synthetic_drive_row() {
        let mut t = ChannelTable::new();
        t.channels.push(Channel::new(1));
        t.channels.push(Channel::new(2));
        let e = engine_table_with_drive(&t);
        let drives: Vec<_> = e
            .channels
            .iter()
            .filter(|c| c.role == ChannelRole::Drive)
            .collect();
        assert_eq!(drives.len(), 1, "one synthetic drive row injected");
        assert_eq!(drives[0].index, 3, "appended after the highest index");
        assert_eq!(e.channels.len(), 3);
    }

    #[test]
    fn a_table_with_a_drive_row_is_untouched() {
        let mut t = ChannelTable::new();
        t.channels.push(Channel::new(1));
        let mut d = Channel::new(2);
        d.role = ChannelRole::Drive;
        t.channels.push(d);
        let e = engine_table_with_drive(&t);
        assert_eq!(e.channels.len(), 2, "no second drive row");
    }
}

#[cfg(test)]
mod drive_words_tests {
    use super::*;

    #[test]
    fn drives_print_three_significant_figures_in_a_readable_unit() {
        for (v, want) in [
            (1.5, "1.50 V"),
            (0.2, "200 mV"),
            (0.05, "50.0 mV"),
            (0.0100, "10.0 mV"),
            (0.000_5, "500 uV"),
            (0.000_1, "100 uV"),
            (1.5e-5, "15.0 uV"),
            (2.0e-5, "20.0 uV"),
            (0.014_436, "14.4 mV"),
            (0.099_96, "100 mV"),
            (0.0, "0 V"),
        ] {
            assert_eq!(vrms_words(v), want, "{v}");
        }
        assert_eq!(sig3(0.014_141), "0.0141");
        assert_eq!(sig3(1.087_7), "1.09");
        assert_eq!(sig3(4.28), "4.28");
        assert_eq!(sig3(0.099_96), "0.100");
    }
}

#[cfg(test)]
mod clip_sigma_tests {
    use super::*;

    #[test]
    fn a_nan_or_non_positive_sigma_leaves_the_drive_unclipped() {
        // A NaN sigma reaching the clamp would panic (`f64::clamp` on NaN bounds).
        for sigma in [f64::NAN, 0.0, -1.0] {
            let mut d = vec![0.1, -5.0, 0.2, 4.0];
            let before = d.clone();
            RandomService::clip_sigma(&mut d, sigma);
            assert_eq!(d, before, "sigma {sigma}");
        }
    }
}

/// One segment's drive-continuity timing. The two candidate producers
/// of a per-segment drive dropout, measured at their source so a host can log
/// them without this crate taking a logging dependency.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct SegmentTiming {
    /// Wall-clock from the previous segment's end to this one's start. Nothing
    /// writes AO during this window (control DSP + drive synthesis), so a value
    /// approaching the committed AO queue depth means the output starves.
    pub gap_ms: f64,
    /// How long the segment's acquisition itself took.
    pub ran_ms: f64,
    /// Frames driven as literal zero because the engine's tick budget outran
    /// the synthesized drive record.
    pub zero_filled: usize,
    /// `zero_filled` expressed as milliseconds at the configured rate.
    pub zero_ms: f64,
    /// Drive synthesis alone (COLA), inside the unfed window.
    pub synth_ms: f64,
    /// The whole PRE-acquisition phase of this tick (law PSD -> notch -> clamp
    /// -> synthesis). The rest of `gap_ms` is the POST-acquisition analysis of
    /// the previous segment.
    pub pre_ms: f64,
}
