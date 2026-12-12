//! The WebSocket server: one [`Service`] shared by every connection.
//!
//! A run belongs to the service, not to a connection. One connection at a time holds
//! control ([`crate::session`]); every connection receives every event. Requests on
//! one connection are answered independently (a slow `random.abort` does not hold up
//! a `random.state`), so responses can arrive out of request order; the `id` pairs
//! them.
//!
//! The service listens on loopback only ([`check_loopback`]): every client is on the
//! computer that runs the test.
//! Agent clients are the one exception: while the station's seat setting is on, they
//! reach the same service on a listener of their own ([`crate::agent_seat`]), over
//! TLS with an installed certificate, and their connections carry the client
//! ([`Conn::agent`]).

use crate::agent_client::{AgentClient, SeatOff, SiteCeiling};
use crate::codec::{self, Arrays, Frame};
use crate::mimo::driver::DriverFactory;
use crate::mimo::MimoRun;
use crate::profiles;
use crate::protocol::{self, ErrorCode, MethodError, Request};
use crate::random::backend::{ABORT, STOP};
use crate::random::config as rconfig;
use crate::random::run::{self as rrun, ArmContext, Cmd, LevelTarget, RunPlan, RunShared};
use crate::random::subscribe::{self, Subscription};
use crate::random::view::{self, RunView, State, StationRef};
use crate::random::RandomRun;
use crate::seat_protected;
use crate::seat_setting::SeatSummary;
use crate::session::{self, ConnId, Session, Signed};
use crate::sim::{self, RunRequest, SimRun};
use crate::station::{self, NiScanner, Selection, StationPlan, Stations};
use crate::table::{self, StationContext, Table};
use futures_util::{SinkExt, StreamExt};
use hertzforge_random::RunMode;
use serde_json::{json, Map, Value};
use std::collections::HashMap;
use std::io::Write;
use std::net::IpAddr;
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};
use tokio::net::TcpListener;
use tokio::sync::{broadcast, mpsc, watch, Mutex};
use tokio_tungstenite::tungstenite::Message;

#[path = "server_mimo.rs"]
mod mimo_methods;

#[path = "server_shock.rs"]
mod shock_methods;

#[path = "server_srs.rs"]
mod srs_methods;

#[path = "server_mimo_shock.rs"]
mod mimo_shock_methods;

#[path = "server_mimo_mixed.rs"]
mod mimo_mixed_methods;
#[path = "server_mimo_sine.rs"]
mod mimo_sine_methods;
#[path = "server_mimo_twr_check.rs"]
mod mimo_twr_check_methods;
#[path = "server_mimo_twr.rs"]
mod mimo_twr_methods;
#[path = "server_mixed.rs"]
mod mixed_methods;
#[path = "server_sine.rs"]
mod sine_methods;

#[path = "server_agent.rs"]
mod agent_methods;
#[path = "server_approvals.rs"]
mod approval_methods;
#[path = "server_explorer.rs"]
mod explorer_methods;
#[path = "server_instruments.rs"]
mod instrument_methods;
#[path = "server_notes.rs"]
mod note_methods;
pub use instrument_methods::BankProvider;
#[path = "server_seat.rs"]
mod seat_methods;
#[path = "server_sequence.rs"]
mod sequence_methods;
pub use seat_methods::CallFlags;
#[path = "server_modal_test.rs"]
mod modal_test_methods;
#[path = "server_playback.rs"]
mod playback_methods;
#[path = "server_recorder.rs"]
mod recorder_methods;
#[path = "server_twr.rs"]
mod twr_methods;
pub use agent_methods::agent_connection;

/// Display event topic of the `sim.*` runs.
pub const DISPLAY_TOPIC: &str = "random.display";
/// Display event period (5 per second), for `random.display` and `random.live`.
pub const DISPLAY_PERIOD: Duration = Duration::from_millis(200);
/// How often the live task looks for frames due: `random.data` runs up to 10 per
/// second, and `random.live` keeps every second look (5 per second).
const LIVE_TICK: Duration = Duration::from_millis(100);
/// How early a `random.data` frame may go against its period, so a 10 Hz
/// subscription is served on every look despite timer jitter.
const DATA_SLACK: Duration = Duration::from_millis(30);
/// How long `sim.stop` waits for the run to wind down.
const STOP_WAIT: Duration = Duration::from_secs(15);
/// Events buffered per connection before a slow client starts losing them.
const EVENT_BUFFER: usize = 256;
/// How long an arm may take: opening and committing NI tasks takes seconds.
const ARM_WAIT: Duration = Duration::from_secs(120);
/// How often the shutdown looks whether the run it stopped has ended.
const SHUTDOWN_POLL: Duration = Duration::from_millis(50);

/// The calls that end or stop a run. None takes a path, and none waits on the
/// seat-folder guard ([`Service::refuse_seat_paths`]): stopping is never delayed
/// by a look at the file system.
pub const PATHLESS_METHODS: [&str; 32] = [
    "sim.stop",
    "random.stop",
    "random.abort",
    "mimo_random.stop",
    "mimo_random.abort",
    "shock.stop",
    "shock.abort",
    "srs.stop",
    "srs.abort",
    "mimo_shock.stop",
    "mimo_shock.abort",
    "mimo_sine.stop",
    "mimo_sine.abort",
    "mimo_twr.stop",
    "mimo_twr.abort",
    "sine.stop",
    "sine.abort",
    "mixed.stop",
    "mixed.abort",
    "mimo_mixed.stop",
    "mimo_mixed.abort",
    "explorer.stop",
    "explorer.abort",
    "playback.stop",
    "playback.abort",
    "modal_test.drive_stop",
    "modal_test.end",
    "modal_test.abort",
    "recorder.stop",
    "recorder.abort",
    "twr.stop",
    "twr.abort",
];

/// The methods that could start a drive or raise one. Once shutdown has begun
/// ([`Service::shutdown`]) they are refused; one already under way finishes first.
pub(crate) const DRIVE_METHODS: [&str; 83] = [
    "random.arm",
    "random.start",
    "random.proceed",
    "random.level",
    "random.mode",
    "sim.start",
    "mimo_random.start",
    "mimo_random.proceed",
    "mimo_random.override",
    "mimo_random.exclude",
    "shock.arm",
    "shock.start",
    "shock.proceed",
    "shock.fire",
    "shock.level",
    "shock.train",
    "shock.burst",
    "srs.arm",
    "srs.start",
    "srs.proceed",
    "srs.fire",
    "srs.level",
    "sine.arm",
    "sine.start",
    "sine.proceed",
    "sine.level",
    "sine.mode",
    "sine.resume",
    "sine.reverse",
    "sine.jog",
    "sine.goto",
    "sine.adjust",
    "mixed.arm",
    "mixed.start",
    "mixed.proceed",
    "mixed.level",
    "mixed.mode",
    "mixed.resume",
    "mixed.part",
    "mixed.adjust",
    "twr.arm",
    "twr.start",
    "twr.proceed",
    "twr.iterate",
    "twr.play",
    "twr.level",
    "explorer.start",
    "explorer.steer",
    "explorer.sweep",
    "playback.start",
    "modal_test.start",
    "modal_test.arm",
    "modal_test.drive_start",
    "recorder.start",
    "recorder.arm",
    "recorder.record",
    "mimo_shock.arm",
    "mimo_shock.start",
    "mimo_shock.proceed",
    "mimo_shock.fire",
    "mimo_sine.arm",
    "mimo_sine.start",
    "mimo_sine.proceed",
    "mimo_sine.level",
    "mimo_sine.mode",
    "mimo_sine.resume",
    "mimo_sine.jog",
    "mimo_sine.goto",
    "mimo_twr.arm",
    "mimo_twr.start",
    "mimo_twr.resolve_hold",
    "mimo_twr.proceed",
    "mimo_twr.iterate",
    "mimo_twr.play",
    "mimo_twr.level",
    "mimo_mixed.arm",
    "mimo_mixed.start",
    "mimo_mixed.proceed",
    "mimo_mixed.override",
    "mimo_mixed.level",
    "mimo_mixed.mode",
    "mimo_mixed.resume",
    "mimo_mixed.part",
];

/// The methods this service serves, each by name, as the unknown-method message
/// lists them.
pub fn served_methods() -> Vec<&'static str> {
    METHODS
        .split([',', ' '])
        .filter(|w| !w.is_empty() && *w != "and")
        .collect()
}

/// The methods this service serves, for the unknown-method message.
pub(crate) const METHODS: &str = "session.state, session.claim, session.release, station.list, \
    station.select, channels.get, channels.set, channels.apply, random.configure, random.arm, random.start, \
    random.proceed, random.level, random.mode, random.stop, random.abort, random.reset, \
    random.clear, random.state, random.config, random.log, random.subscribe, mimo_random.setup, \
    mimo_random.validate, mimo_random.start, mimo_random.proceed, mimo_random.override, \
    mimo_random.exclude, mimo_random.iterate_prediction, mimo_random.stop, mimo_random.abort, mimo_random.status, \
    mimo_random.report, mimo_random.subscribe, mimo_random.identification.save, \
    mimo_random.identification.load, mimo_random.reference.build_breakpoints, \
    mimo_random.reference.build_rigid_body, mimo_random.reference.validate, \
    mimo_random.reference.import, shock.configure, shock.config, shock.preview, shock.arm, \
    shock.start, shock.proceed, shock.fire, shock.level, shock.train, shock.burst, shock.stop, \
    shock.abort, shock.reset, shock.clear, shock.state, shock.log, shock.subscribe, \
    shock.pulses, shock.pulse, srs.configure, srs.config, srs.preview, srs.target.import, \
    srs.table.import, srs.arm, srs.start, srs.proceed, srs.fire, srs.level, srs.stop, srs.abort, \
    srs.reset, srs.clear, srs.state, srs.log, srs.subscribe, srs.pulses, srs.pulse, \
    mimo_shock.configure, mimo_shock.config, mimo_shock.arm, mimo_shock.start, \
    mimo_shock.proceed, mimo_shock.fire, mimo_shock.stop, mimo_shock.abort, mimo_shock.reset, \
    mimo_shock.clear, mimo_shock.state, mimo_shock.log, mimo_shock.subscribe, \
    mimo_shock.pulses, mimo_shock.pulse, \
    mimo_sine.configure, mimo_sine.config, mimo_sine.arm, mimo_sine.start, mimo_sine.proceed, \
    mimo_sine.level, mimo_sine.mode, mimo_sine.hold, mimo_sine.resume, mimo_sine.reverse, \
    mimo_sine.jog, mimo_sine.goto, mimo_sine.stop, mimo_sine.abort, mimo_sine.reset, \
    mimo_sine.clear, mimo_sine.state, mimo_sine.log, mimo_sine.report, mimo_sine.subscribe, \
    mimo_twr.configure, mimo_twr.config, mimo_twr.reference.import, mimo_twr.arm, \
    mimo_twr.start, mimo_twr.resolve_hold, mimo_twr.proceed, mimo_twr.iterate, mimo_twr.play, \
    mimo_twr.level, mimo_twr.stop, mimo_twr.abort, mimo_twr.reset, mimo_twr.clear, \
    mimo_twr.state, mimo_twr.log, mimo_twr.plays, mimo_twr.record, mimo_twr.report, \
    mimo_twr.subscribe, \
    mimo_mixed.configure, mimo_mixed.config, mimo_mixed.arm, mimo_mixed.start, \
    mimo_mixed.proceed, mimo_mixed.override, mimo_mixed.level, mimo_mixed.mode, \
    mimo_mixed.hold, mimo_mixed.resume, mimo_mixed.part, mimo_mixed.stop, mimo_mixed.abort, \
    mimo_mixed.reset, mimo_mixed.clear, mimo_mixed.state, \
    mimo_mixed.log, mimo_mixed.subscribe, mimo_mixed.reference.build_breakpoints, \
    mimo_mixed.reference.build_rigid_body, mimo_mixed.reference.validate, \
    mimo_mixed.reference.import, \
    sine.configure, sine.config, sine.profile.import, sine.profile.validate, sine.arm, \
    sine.start, sine.proceed, sine.level, sine.mode, sine.hold, sine.resume, sine.reverse, \
    sine.jog, sine.goto, sine.adjust, sine.stop, sine.abort, sine.reset, sine.clear, \
    sine.state, sine.log, sine.subscribe, mixed.configure, mixed.config, mixed.arm, \
    mixed.start, mixed.proceed, mixed.level, mixed.mode, mixed.hold, mixed.resume, mixed.part, \
    mixed.adjust, mixed.stop, mixed.abort, mixed.reset, mixed.clear, mixed.state, mixed.log, \
    mixed.subscribe, twr.configure, twr.config, twr.reference.import, \
    twr.reference.preview, twr.arm, twr.start, twr.proceed, twr.iterate, twr.play, twr.level, \
    twr.freeze, twr.stop, twr.abort, twr.reset, twr.clear, twr.state, twr.log, twr.subscribe, \
    twr.plays, twr.record, explorer.configure, explorer.config, explorer.start, explorer.steer, \
    explorer.sweep, explorer.hold, explorer.stop, explorer.abort, explorer.survey, \
    explorer.survey.clear, explorer.reset, explorer.clear, explorer.state, explorer.log, \
    explorer.subscribe, recorder.configure, recorder.config, recorder.start, recorder.arm, \
    recorder.disarm, recorder.record, recorder.cut, recorder.stop, recorder.abort, \
    recorder.recordings, recorder.marks, recorder.reset, recorder.clear, recorder.state, \
    recorder.log, recorder.subscribe, playback.configure, playback.config, \
    playback.start, playback.stop, playback.abort, playback.reset, playback.clear, \
    playback.state, playback.log, modal_test.configure, modal_test.config, \
    modal_test.start, modal_test.select, modal_test.next, modal_test.previous, \
    modal_test.arm, modal_test.disarm, modal_test.accept, modal_test.reject, \
    modal_test.undo, modal_test.clear_point, modal_test.target_from_hit, modal_test.drive_start, \
    modal_test.drive_stop, modal_test.sim_hit, modal_test.end, modal_test.abort, \
    modal_test.reset, modal_test.clear, modal_test.state, modal_test.log, laws.list, laws.import, laws.check, sim.profiles, \
    sim.start, sim.stop, sim.state, seat.hand_off, seat.take_back, seat.request, \
    seat.approve, seat.decline, seat.why, seat.answer, seat.setup_ready, run.outcome, \
    run.note, sequence.load, sequence.validate, sequence.start, sequence.status, \
    sequence.stop, instrument.list, instrument.read and instrument.action";

/// Refuse to serve anywhere but loopback. `localhost` and any loopback address pass.
pub fn check_loopback(host: &str) -> Result<(), String> {
    if host.eq_ignore_ascii_case("localhost") {
        return Ok(());
    }
    let ip: Option<IpAddr> = host
        .trim_start_matches('[')
        .trim_end_matches(']')
        .parse()
        .ok();
    match ip {
        Some(ip) if ip.is_loopback() => Ok(()),
        _ => Err(format!(
            "sds-control serves loopback only, and \"{host}\" is not a loopback address. Every \
             client of the control service runs on the computer that runs the test; use \
             --host 127.0.0.1 (the default), ::1 or localhost."
        )),
    }
}

/// How the service is set up. The defaults are the protocol's; tests shorten the
/// timers, give a fixed NI scan and run the simulator unpaced.
pub struct ServiceOptions {
    pub heartbeat: Duration,
    pub timeout: Duration,
    pub scanner: Arc<dyn NiScanner>,
    /// The local data directory: the NI hardware lock lives here.
    pub data_root: PathBuf,
    /// Where run folders go (`None`: the data root); see [`ServiceOptions::records_root`].
    pub capture_root: Option<PathBuf>,
    /// Simulated seconds per wall second for `random.*` on the simulator.
    pub sim_speed: f64,
    /// What the hardware lock names as this service's address.
    pub bind: String,
    /// Makes the driver of a MIMO run (`None`: the controller's MIMO Random service
    /// through [`crate::mimo::adapter::ServiceDriver`]). Tests that need no real run
    /// give [`simulated_mimo_driver`].
    pub mimo_driver: Option<DriverFactory>,
    /// Makes the engine of a classical shock run (`None`: the controller's
    /// classical shock service, [`crate::shock::engine::ServiceEngine`]). Tests that
    /// need no real run give [`simulated_shock_engine`].
    pub shock_engine: Option<crate::shock::engine::EngineFactory>,
    /// Makes the engine of an SRS shock run (`None`: the controller's SRS shock
    /// service, [`crate::srs::engine::ServiceEngine`]). Tests that need no real run
    /// give [`simulated_srs_engine`].
    pub srs_engine: Option<crate::srs::engine::EngineFactory>,
    /// Makes the engine of a TWR run (`None`: the controller's TWR service,
    /// [`crate::twr::engine::ServiceEngine`]). Tests that need no real run give
    /// [`simulated_twr_engine`].
    pub twr_engine: Option<crate::twr::engine::EngineFactory>,
    /// How a run's record is written (`docs/run-folder.md`).
    pub record: crate::record::RecordOptions,
    /// Whether the service keeps its channel table in the data root across restarts
    /// (`crate::table_keep`). The service itself does; the default is off, so a
    /// service made in a test reads no table it did not write.
    pub keep_table: bool,
    /// The deadline of every MIMO Sine law call on the simulator, in place of the
    /// setup's `guards.law_budget` (`None`: the setup's): a run's on the simulator
    /// and every case of `laws.check`, which runs on the simulator. A hardware
    /// station ignores it and keeps the setup's
    /// (`hertzforge_mimo_sine::service::law_budget_s`). The setup's deadline is a
    /// quarter of a 10 ms tick on the wall clock, and a loaded machine can hold a
    /// thread longer than that; at engage, where one miss stops the run, that
    /// stopped a run, and failed a check case, with nothing wrong in it. So the
    /// wire tests pass `hertzforge_engine::TEST_RELAX_COMPUTE_BUDGET` by name, as
    /// the MIMO Sine engine's and the laws crate's own tests do. The service
    /// leaves it `None`, so a user's check holds every call to the setup's budget.
    pub mimo_sine_law_budget: Option<Duration>,
    /// The clocks the MIMO Mixed check's law calls are timed on, in place of the
    /// wall clock (`None`: the wall clock, against the run's own budget, as a user's
    /// check runs). The check runs on the simulator, whose time stands still while a
    /// law computes; a loaded machine reading the wall clock late once at a tone
    /// law's engage, where one late call stops the run, failed a case with nothing
    /// wrong in it. So the wire tests pass a stopped clock.
    pub mimo_mixed_check_clocks: Option<hertzforge_mimo_mixed_laws::MimoMixedCheckClocks>,
    /// How long a series handed to an agent without walk-away goes on with no
    /// person's connection open before it stops at its next step ([`PERSON_GRACE`]).
    pub person_grace: Duration,
}

/// How long a series handed off without walk-away goes on with nobody's connection
/// open but agents' (a screen reconnecting, a laptop's lid closed a moment); then it
/// stops at its next step, and a live run finishes under its own rules.
pub const PERSON_GRACE: Duration = Duration::from_secs(30);

/// The simulated MIMO driver ([`crate::mimo::sim::SimulatedMimoDriver`]) at `speed`
/// simulated seconds per wall second: for wire tests that exercise the protocol
/// without the controller's service. A run never uses it unless given it here.
pub fn simulated_mimo_driver(speed: f64) -> DriverFactory {
    Arc::new(move |_ctx| {
        Box::new(crate::mimo::sim::SimulatedMimoDriver::new(
            crate::mimo::sim::SimClock::wall(speed),
        ))
    })
}

/// The simulated classical shock engine ([`crate::shock::sim::SimulatedEngine`]):
/// for wire tests that exercise the protocol without the controller's service. A run
/// never uses it unless given it here.
pub fn simulated_shock_engine() -> crate::shock::engine::EngineFactory {
    Arc::new(|ctx| Box::new(crate::shock::sim::SimulatedEngine::new(ctx.clone())))
}

/// The simulated SRS shock engine ([`crate::srs::sim::SimulatedEngine`]): for wire
/// tests that exercise the protocol without the controller's service. A run never
/// uses it unless given it here.
pub fn simulated_srs_engine() -> crate::srs::engine::EngineFactory {
    Arc::new(|ctx| Box::new(crate::srs::sim::SimulatedEngine::new(ctx.clone())))
}

/// The simulated TWR engine ([`crate::twr::sim::SimulatedEngine`]): for wire tests
/// that exercise the protocol without the controller's service. A run never uses it
/// unless given it here.
pub fn simulated_twr_engine() -> crate::twr::engine::EngineFactory {
    Arc::new(|ctx| Box::new(crate::twr::sim::SimulatedEngine::new(ctx.clone())))
}

impl ServiceOptions {
    /// Where every module's run folders go: the capture root when one is given,
    /// else the data root. Whether a run records at all is its own capture
    /// setting; this only says where.
    pub fn records_root(&self) -> PathBuf {
        self.capture_root
            .clone()
            .unwrap_or_else(|| self.data_root.clone())
    }
}

impl Default for ServiceOptions {
    fn default() -> Self {
        ServiceOptions {
            heartbeat: session::HEARTBEAT,
            timeout: session::TIMEOUT,
            scanner: Arc::new(station::DriverScanner),
            data_root: hertzforge_capture::default_data_root(),
            capture_root: None,
            sim_speed: 1.0,
            bind: format!("ws://{}:{}/", crate::DEFAULT_HOST, crate::DEFAULT_PORT),
            mimo_driver: None,
            shock_engine: None,
            srs_engine: None,
            twr_engine: None,
            record: crate::record::RecordOptions::default(),
            keep_table: false,
            mimo_sine_law_budget: None,
            mimo_mixed_check_clocks: None,
            person_grace: PERSON_GRACE,
        }
    }
}

/// Which display feed a per-connection frame belongs to: a connection receives a
/// feed's frames only while it holds a subscription to that feed.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Feed {
    Random,
    Mimo,
    Shock,
    Srs,
    MimoShock,
    MimoSine,
    Sine,
    Mixed,
    MimoMixed,
    Twr,
    MimoTwr,
    Explorer,
    Recorder,
}

/// A frame for every connection.
#[derive(Debug, Clone)]
pub enum Out {
    Text(String),
    Binary(Vec<u8>),
    /// A `random.live` frame: for the connections on the default subscription.
    Live(Vec<u8>),
    /// A feed's default frame (`sine.live`): for the connections without a
    /// subscription of their own to that feed.
    DefaultLive(Feed, Vec<u8>),
    /// A `random.data` or `mimo_random.data` frame for one connection only.
    To(ConnId, Feed, Vec<u8>),
    /// `session.changed`, written for each connection with its own role.
    Session {
        seq: u64,
        holder: Option<ConnId>,
        controller: Value,
        orphan_s: Value,
        /// The members an agent holder adds (`Session::seat_members`), or null; boxed
        /// to keep the frame small.
        seat: Box<Value>,
    },
}

impl Out {
    /// The frame as connection `conn` receives it, or `None` when it is not for
    /// `conn`. `subscribed` says whether `conn` has a subscription of its own now,
    /// checked as the frame goes out: once a connection has its answer to
    /// `random.subscribe`, it receives only the frames of its new choice.
    fn to_message(&self, conn: ConnId, subscribed: impl Fn(Feed) -> bool) -> Option<Message> {
        Some(match self {
            Out::Text(t) => Message::Text(t.clone()),
            Out::Binary(b) => Message::Binary(b.clone()),
            Out::Live(b) if !subscribed(Feed::Random) => Message::Binary(b.clone()),
            Out::Live(_) => return None,
            Out::DefaultLive(feed, b) if !subscribed(*feed) => Message::Binary(b.clone()),
            Out::DefaultLive(..) => return None,
            Out::To(to, feed, b) if *to == conn && subscribed(*feed) => Message::Binary(b.clone()),
            Out::To(..) => return None,
            Out::Session {
                seq,
                holder,
                controller,
                orphan_s,
                seat,
            } => {
                let mut data = Session::changed_for(conn, *holder, controller, orphan_s);
                session::add_members(&mut data, seat);
                Message::Text(protocol::event("session.changed", *seq, data).to_string())
            }
        })
    }
}

/// An open connection as the seat sees it: the agent client it arrived as
/// (`None`: a person's) and its address.
#[derive(Debug, Clone)]
pub(crate) struct Peer {
    pub agent: Option<AgentClient>,
    pub addr: String,
}

/// A connection, as the service sees it.
#[derive(Debug, Clone)]
pub struct Conn {
    pub id: ConnId,
    pub peer: String,
    /// The agent client this connection arrived as, on the agent listener
    /// (`crate::agent_seat`); `None`: a person's connection.
    pub agent: Option<AgentClient>,
}

/// One connection's own subscription (schema/PROTOCOL.md, "Live Data
/// Subscriptions") and when it was last sent a frame.
struct Display {
    sub: Arc<Subscription>,
    last: Option<Instant>,
}

#[derive(Default)]
struct SimSlot {
    run: Option<Arc<SimRun>>,
    started: u64,
}

struct Inner {
    session: Session,
    stations: Stations,
    table: Table,
    random: Option<Arc<RandomRun>>,
    runs: u64,
    /// The MIMO setup and its run, beside `random`: one test at a time across both.
    mimo: Option<Arc<MimoRun>>,
    mimo_runs: u64,
    /// The classical shock configuration and its run, beside the others.
    shock: Option<Arc<crate::shock::ShockRun>>,
    shock_runs: u64,
    /// The last `shock.state` sent, how much of the run's log, how many of its
    /// pulses, and whether its identification has been plotted.
    shock_state_key: String,
    shock_log_sent: (String, u64),
    shock_rows_sent: u64,
    shock_ident_sent: bool,
    /// The SRS shock configuration and its run, beside the others, and what of it
    /// has been sent.
    srs: Option<Arc<crate::srs::SrsRun>>,
    srs_runs: u64,
    srs_state_key: String,
    srs_log_sent: (String, u64),
    srs_rows_sent: u64,
    srs_ident_sent: bool,
    /// The MIMO Shock configuration and its run, beside the others, and what of
    /// it has been sent.
    mimo_shock: Option<Arc<crate::mimo_shock::MsRun>>,
    mimo_shock_runs: u64,
    mimo_shock_state_key: String,
    mimo_shock_log_sent: (String, u64),
    mimo_shock_rows_sent: u64,
    mimo_shock_ident_sent: bool,
    /// The MIMO Sine configuration and its run, beside the others, and what of
    /// it has been sent.
    mimo_sine: Option<Arc<crate::mimo_sine::MsineRun>>,
    mimo_sine_runs: u64,
    mimo_sine_state_key: String,
    mimo_sine_log_sent: (String, u64),
    mimo_sine_pass_sent: (String, u64),
    mimo_sine_report_sent: String,
    mimo_twr: Option<Arc<crate::mimo_twr::MtRun>>,
    mimo_twr_runs: u64,
    mimo_twr_state_key: String,
    mimo_twr_log_sent: (String, u64),
    mimo_twr_rows_sent: u64,
    mimo_twr_ident_sent: bool,
    mimo_twr_end_sent: bool,
    /// The Sine configuration and its run, beside the others, and what of it has
    /// been sent.
    sine: Option<Arc<crate::sine::SineRun>>,
    sine_runs: u64,
    sine_state_key: String,
    sine_log_sent: (String, u64),
    /// The Mixed Mode configuration and its run, and what of it has been sent.
    mixed: Option<Arc<crate::mixed::MixedRun>>,
    mixed_runs: u64,
    mixed_state_key: String,
    mixed_log_sent: (String, u64),
    /// The MIMO Mixed Mode configuration and its run, and what of it has been sent.
    mimo_mixed: Option<Arc<crate::mimo_mixed::MimoMixedRun>>,
    mimo_mixed_runs: u64,
    mimo_mixed_state_key: String,
    mimo_mixed_log_sent: (String, u64),
    /// The TWR configuration and its run, beside the others, and what of it has
    /// been sent.
    twr: Option<Arc<crate::twr::TwrRun>>,
    twr_runs: u64,
    twr_state_key: String,
    twr_log_sent: (String, u64),
    twr_rows_sent: u64,
    twr_ident_sent: bool,
    /// The Explorer configuration and its run, beside the others, and what of it has
    /// been sent.
    explorer: Option<Arc<crate::explorer::run::ExplorerRun>>,
    explorer_runs: u64,
    explorer_state_key: String,
    explorer_log_sent: (String, u64),
    /// The Recorder configuration and its run, beside the others, and what of it has
    /// been sent.
    recorder: Option<Arc<crate::recorder::run::RecorderRun>>,
    recorder_runs: u64,
    recorder_state_key: String,
    recorder_log_sent: (String, u64),
    /// The Playback configuration and its run, beside the others, and what of it has
    /// been sent.
    playback: Option<Arc<crate::playback::run::PlaybackRun>>,
    playback_runs: u64,
    playback_state_key: String,
    playback_log_sent: (String, u64),
    /// The Modal Test's configuration and its run, and what of it has been sent.
    modal_test: Option<Arc<crate::modal_test::run::ModalRun>>,
    modal_test_runs: u64,
    modal_test_state_key: String,
    modal_test_log_sent: (String, u64),
    sim: SimSlot,
    /// The last `random.state` sent, and how much of the current run's log.
    state_key: String,
    log_sent: (String, u64),
}

impl Inner {
    fn random_live(&self) -> bool {
        self.random
            .as_ref()
            .is_some_and(|r| r.view().state.is_live())
    }

    fn mimo_live(&self) -> bool {
        self.mimo.as_ref().is_some_and(|m| m.is_live())
    }

    fn shock_live(&self) -> bool {
        self.shock
            .as_ref()
            .is_some_and(|s| s.view().state.is_live())
    }

    fn srs_live(&self) -> bool {
        self.srs.as_ref().is_some_and(|s| s.view().state.is_live())
    }

    fn mimo_shock_live(&self) -> bool {
        self.mimo_shock
            .as_ref()
            .is_some_and(|s| s.view().state.is_live())
    }

    fn sine_live(&self) -> bool {
        self.sine.as_ref().is_some_and(|s| s.view().state.is_live())
    }

    fn mimo_sine_live(&self) -> bool {
        self.mimo_sine
            .as_ref()
            .is_some_and(|s| s.view().state.is_live())
    }

    fn mimo_twr_live(&self) -> bool {
        self.mimo_twr
            .as_ref()
            .is_some_and(|s| s.view().state.is_live())
    }

    fn mixed_live(&self) -> bool {
        self.mixed
            .as_ref()
            .is_some_and(|s| s.view().state.is_live())
    }

    fn mimo_mixed_live(&self) -> bool {
        self.mimo_mixed
            .as_ref()
            .is_some_and(|s| s.view().state.is_live())
    }

    fn twr_live(&self) -> bool {
        self.twr.as_ref().is_some_and(|s| s.view().state.is_live())
    }

    fn explorer_live(&self) -> bool {
        self.explorer
            .as_ref()
            .is_some_and(|s| s.view().state.is_live())
    }

    fn recorder_live(&self) -> bool {
        self.recorder
            .as_ref()
            .is_some_and(|s| s.view().state.is_live())
    }

    fn playback_live(&self) -> bool {
        self.playback
            .as_ref()
            .is_some_and(|s| s.view().state.is_live())
    }

    fn modal_test_live(&self) -> bool {
        self.modal_test.as_ref().is_some_and(|s| s.view().is_live())
    }

    /// Any run live, Random, MIMO, classical shock, SRS shock, Sine or TWR: what
    /// the session's orphan clock guards.
    fn any_live(&self) -> bool {
        self.random_live()
            || self.mimo_live()
            || self.shock_live()
            || self.srs_live()
            || self.mimo_shock_live()
            || self.mimo_sine_live()
            || self.mimo_twr_live()
            || self.sine_live()
            || self.mixed_live()
            || self.mimo_mixed_live()
            || self.twr_live()
            || self.explorer_live()
            || self.recorder_live()
            || self.playback_live()
            || self.modal_test_live()
    }

    fn sim_running(&self) -> bool {
        self.sim.run.as_ref().is_some_and(|r| !r.is_finished())
    }

    fn ctx(&self) -> StationContext<'_> {
        StationContext {
            selection: self.stations.selected(),
            scan: self.stations.devices(),
        }
    }

    fn run_active(&self) -> Result<(), MethodError> {
        if let Some(r) = &self.random {
            let v = r.view();
            if v.state.is_live() {
                return Err(MethodError::named(
                    ErrorCode::Refused,
                    "run_active",
                    format!("Run {} is {}; stop it first.", r.id, v.state.name()),
                )
                .with_detail(json!({"run_id": r.id})));
            }
        }
        if let Some(m) = &self.mimo {
            let state = m.state();
            if state.is_live() {
                return Err(MethodError::named(
                    ErrorCode::Refused,
                    "run_active",
                    format!("MIMO run {} is {}; stop it first.", m.id, state.name()),
                )
                .with_detail(json!({"run_id": m.id})));
            }
        }
        if let Some(s) = &self.shock {
            let v = s.view();
            if v.state.is_live() {
                return Err(MethodError::named(
                    ErrorCode::Refused,
                    "run_active",
                    format!(
                        "Classical shock run {} is {}; stop it first.",
                        s.id,
                        v.state.name()
                    ),
                )
                .with_detail(json!({"run_id": s.id})));
            }
        }
        if let Some(s) = &self.srs {
            let v = s.view();
            if v.state.is_live() {
                return Err(MethodError::named(
                    ErrorCode::Refused,
                    "run_active",
                    format!(
                        "SRS shock run {} is {}; stop it first.",
                        s.id,
                        v.state.name()
                    ),
                )
                .with_detail(json!({"run_id": s.id})));
            }
        }
        if let Some(s) = &self.mimo_shock {
            let v = s.view();
            if v.state.is_live() {
                return Err(MethodError::named(
                    ErrorCode::Refused,
                    "run_active",
                    format!(
                        "MIMO Shock run {} is {}; stop it first.",
                        s.id,
                        v.state.name()
                    ),
                )
                .with_detail(json!({"run_id": s.id})));
            }
        }
        if let Some(s) = &self.mimo_sine {
            let v = s.view();
            if v.state.is_live() {
                return Err(MethodError::named(
                    ErrorCode::Refused,
                    "run_active",
                    format!(
                        "MIMO Sine run {} is {}; stop it first.",
                        s.id,
                        v.state.name()
                    ),
                )
                .with_detail(json!({"run_id": s.id})));
            }
        }
        if let Some(s) = &self.mimo_twr {
            let v = s.view();
            if v.state.is_live() {
                return Err(MethodError::named(
                    ErrorCode::Refused,
                    "run_active",
                    format!(
                        "MIMO TWR run {} is {}; stop it first.",
                        s.id,
                        v.state.name()
                    ),
                )
                .with_detail(json!({"run_id": s.id})));
            }
        }
        if let Some(s) = &self.sine {
            let v = s.view();
            if v.state.is_live() {
                return Err(MethodError::named(
                    ErrorCode::Refused,
                    "run_active",
                    format!("Sine run {} is {}; stop it first.", s.id, v.state.name()),
                )
                .with_detail(json!({"run_id": s.id})));
            }
        }
        if let Some(s) = &self.mimo_mixed {
            let v = s.view();
            if v.state.is_live() {
                return Err(MethodError::named(
                    ErrorCode::Refused,
                    "run_active",
                    format!(
                        "MIMO Mixed Mode run {} is {}; stop it first.",
                        s.id,
                        v.state.name()
                    ),
                )
                .with_detail(json!({"run_id": s.id})));
            }
        }
        if let Some(s) = &self.mixed {
            let v = s.view();
            if v.state.is_live() {
                return Err(MethodError::named(
                    ErrorCode::Refused,
                    "run_active",
                    format!(
                        "Mixed Mode run {} is {}; stop it first.",
                        s.id,
                        v.state.name()
                    ),
                )
                .with_detail(json!({"run_id": s.id})));
            }
        }
        if let Some(s) = &self.twr {
            let v = s.view();
            if v.state.is_live() {
                return Err(MethodError::named(
                    ErrorCode::Refused,
                    "run_active",
                    format!("TWR run {} is {}; stop it first.", s.id, v.state.name()),
                )
                .with_detail(json!({"run_id": s.id})));
            }
        }
        if let Some(s) = &self.explorer {
            let v = s.view();
            if v.state.is_live() {
                return Err(MethodError::named(
                    ErrorCode::Refused,
                    "run_active",
                    format!(
                        "Explorer run {} is {}; stop it first.",
                        s.id,
                        v.state.name()
                    ),
                )
                .with_detail(json!({"run_id": s.id})));
            }
        }
        if let Some(s) = &self.playback {
            let v = s.view();
            if v.state.is_live() {
                return Err(MethodError::named(
                    ErrorCode::Refused,
                    "run_active",
                    format!(
                        "Playback run {} is {}; stop it first.",
                        s.id,
                        v.state.name()
                    ),
                )
                .with_detail(json!({"run_id": s.id})));
            }
        }
        if let Some(s) = &self.modal_test {
            let v = s.view();
            if v.is_live() {
                return Err(MethodError::named(
                    ErrorCode::Refused,
                    "run_active",
                    format!("Modal Test {} is {}; end it first.", s.id, v.state),
                )
                .with_detail(json!({"run_id": s.id})));
            }
        }
        if let Some(s) = &self.recorder {
            let v = s.view();
            if v.state.is_live() {
                return Err(MethodError::named(
                    ErrorCode::Refused,
                    "run_active",
                    format!(
                        "Recorder run {} is {}; stop it first.",
                        s.id,
                        v.state.name()
                    ),
                )
                .with_detail(json!({"run_id": s.id})));
            }
        }
        Ok(())
    }

    fn need_run(&self) -> Result<Arc<RandomRun>, MethodError> {
        self.random.clone().ok_or_else(|| {
            MethodError::named(
                ErrorCode::Refused,
                "not_configured",
                "Random is not configured; configure a test first.",
            )
        })
    }
}

/// The control service.
pub struct Service {
    opts: ServiceOptions,
    inner: Mutex<Inner>,
    events: broadcast::Sender<Arc<Out>>,
    seq: AtomicU64,
    conns: AtomicU64,
    notify: mpsc::UnboundedSender<rrun::Notice>,
    notices: std::sync::Mutex<Option<mpsc::UnboundedReceiver<rrun::Notice>>>,
    background: AtomicBool,
    /// The connections with a subscription of their own; every other connection is
    /// on the default subscription (`random.live`).
    displays: std::sync::Mutex<HashMap<ConnId, Display>>,
    /// The connections with a MIMO display subscription.
    mimo_displays: std::sync::Mutex<HashMap<ConnId, mimo_methods::MimoDisplay>>,
    /// The connections with a classical shock display subscription.
    shock_displays: std::sync::Mutex<HashMap<ConnId, shock_methods::ShockDisplay>>,
    /// Classical shock runs' publishes, in order.
    shock_notify: mpsc::UnboundedSender<crate::pulse::rails::Notice<crate::shock::view::ShockView>>,
    shock_notices: std::sync::Mutex<
        Option<mpsc::UnboundedReceiver<crate::pulse::rails::Notice<crate::shock::view::ShockView>>>,
    >,
    /// The connections with an SRS shock display subscription.
    srs_displays: std::sync::Mutex<HashMap<ConnId, srs_methods::SrsDisplay>>,
    /// SRS shock runs' publishes, in order.
    srs_notify: mpsc::UnboundedSender<crate::pulse::rails::Notice<crate::srs::view::SrsView>>,
    srs_notices: std::sync::Mutex<
        Option<mpsc::UnboundedReceiver<crate::pulse::rails::Notice<crate::srs::view::SrsView>>>,
    >,
    /// The connections with a MIMO Shock display subscription.
    mimo_shock_displays: std::sync::Mutex<HashMap<ConnId, mimo_shock_methods::MsDisplay>>,
    /// MIMO Shock runs' publishes, in order.
    mimo_shock_notify:
        mpsc::UnboundedSender<crate::pulse::rails::Notice<crate::mimo_shock::view::MsView>>,
    mimo_shock_notices: std::sync::Mutex<
        Option<
            mpsc::UnboundedReceiver<crate::pulse::rails::Notice<crate::mimo_shock::view::MsView>>,
        >,
    >,
    /// The connections with a MIMO Sine display subscription.
    mimo_sine_displays: std::sync::Mutex<HashMap<ConnId, mimo_sine_methods::MsineDisplay>>,
    /// MIMO Sine runs' publishes, in order.
    mimo_sine_notify: mpsc::UnboundedSender<crate::mimo_sine::run::Notice>,
    mimo_sine_notices:
        std::sync::Mutex<Option<mpsc::UnboundedReceiver<crate::mimo_sine::run::Notice>>>,
    /// MIMO TWR runs' publishes, in order.
    mimo_twr_notify:
        mpsc::UnboundedSender<crate::pulse::rails::Notice<crate::mimo_twr::view::MtView>>,
    mimo_twr_notices: std::sync::Mutex<
        Option<mpsc::UnboundedReceiver<crate::pulse::rails::Notice<crate::mimo_twr::view::MtView>>>,
    >,
    /// The connections with a Sine display subscription.
    sine_displays: std::sync::Mutex<HashMap<ConnId, sine_methods::SineDisplay>>,
    /// Sine runs' publishes, in order.
    sine_notify: mpsc::UnboundedSender<crate::sine::run::Notice>,
    sine_notices: std::sync::Mutex<Option<mpsc::UnboundedReceiver<crate::sine::run::Notice>>>,
    /// The connections with a Mixed Mode display subscription.
    mixed_displays: std::sync::Mutex<HashMap<ConnId, mixed_methods::MixedDisplay>>,
    /// Mixed Mode runs' publishes, in order.
    mixed_notify: mpsc::UnboundedSender<crate::mixed::Notice>,
    mixed_notices: std::sync::Mutex<Option<mpsc::UnboundedReceiver<crate::mixed::Notice>>>,
    /// The connections with a MIMO Mixed Mode display subscription.
    mimo_mixed_displays: std::sync::Mutex<HashMap<ConnId, mimo_mixed_methods::MimoMixedDisplay>>,
    /// MIMO Mixed Mode runs' publishes, in order.
    mimo_mixed_notify: mpsc::UnboundedSender<crate::mimo_mixed::Notice>,
    mimo_mixed_notices:
        std::sync::Mutex<Option<mpsc::UnboundedReceiver<crate::mimo_mixed::Notice>>>,
    /// The connections with a TWR display subscription.
    twr_displays: std::sync::Mutex<HashMap<ConnId, twr_methods::TwrDisplay>>,
    /// The connections with a MIMO TWR display subscription.
    mimo_twr_displays: std::sync::Mutex<HashMap<ConnId, mimo_twr_methods::MtDisplay>>,
    /// TWR runs' publishes, in order.
    twr_notify: mpsc::UnboundedSender<crate::twr::run::Notice>,
    twr_notices: std::sync::Mutex<Option<mpsc::UnboundedReceiver<crate::twr::run::Notice>>>,
    /// The connections with an Explorer display subscription.
    explorer_displays: std::sync::Mutex<HashMap<ConnId, explorer_methods::ExplorerDisplay>>,
    /// Explorer runs' publishes, in order.
    explorer_notify:
        mpsc::UnboundedSender<crate::pulse::rails::Notice<crate::explorer::view::ExplorerView>>,
    explorer_notices: std::sync::Mutex<
        Option<
            mpsc::UnboundedReceiver<
                crate::pulse::rails::Notice<crate::explorer::view::ExplorerView>,
            >,
        >,
    >,
    /// The connections with a Recorder display subscription.
    recorder_displays: std::sync::Mutex<HashMap<ConnId, recorder_methods::RecorderDisplay>>,
    /// Recorder runs' publishes, in order.
    recorder_notify:
        mpsc::UnboundedSender<crate::pulse::rails::Notice<crate::recorder::view::RecorderView>>,
    recorder_notices: std::sync::Mutex<
        Option<
            mpsc::UnboundedReceiver<
                crate::pulse::rails::Notice<crate::recorder::view::RecorderView>,
            >,
        >,
    >,
    /// Modal Test runs' publishes, in order.
    modal_test_notify:
        mpsc::UnboundedSender<crate::pulse::rails::Notice<crate::modal_test::run::ModalView>>,
    modal_test_notices: std::sync::Mutex<
        Option<
            mpsc::UnboundedReceiver<crate::pulse::rails::Notice<crate::modal_test::run::ModalView>>,
        >,
    >,
    /// Playback runs' publishes, in order.
    playback_notify:
        mpsc::UnboundedSender<crate::pulse::rails::Notice<crate::playback::run::PlaybackView>>,
    playback_notices: std::sync::Mutex<
        Option<
            mpsc::UnboundedReceiver<
                crate::pulse::rails::Notice<crate::playback::run::PlaybackView>,
            >,
        >,
    >,
    /// The signal a Recorder run on the simulator carries (the stated source unless a
    /// test installs another).
    recorder_signal: recorder_methods::SignalSlot,
    /// The control-law catalog, opened on first use.
    catalog: Arc<std::sync::Mutex<Option<hertzforge_random_laws::LawCatalog>>>,
    /// Set when shutdown begins: [`DRIVE_METHODS`] are refused from then on.
    closing: AtomicBool,
    /// Held shared by each of [`DRIVE_METHODS`] while it runs, and taken whole by the
    /// shutdown, so a method that passed the check before shutdown began has finished
    /// before the shutdown looks for a live run.
    drive_gate: tokio::sync::RwLock<()>,
    /// Held across a call that changes the setup, drives, or decides for the seat,
    /// from the seat's check through the call to its effect on the approvals: an
    /// agent's start is checked against the setup the module runs, never one a
    /// configure in flight is about to replace.
    seat_serial: tokio::sync::Mutex<()>,
    /// The connections now open, each with the agent client it arrived as (`None`:
    /// a person's) and its address.
    peers: std::sync::Mutex<HashMap<ConnId, Peer>>,
    /// Since when no person's connection has been open (`None` while one is): a
    /// series handed off without walk-away needs a person present.
    people_gone: std::sync::Mutex<Option<Instant>>,
    /// The highest level the site allows an agent client: the station's seat
    /// setting the service watches, else [`SeatOff`].
    site_ceiling: std::sync::RwLock<Arc<dyn SiteCeiling>>,
    /// The pre-run checks the last accepted setup of each setup method answered
    /// (the warning stop condition, `seat.request`).
    checks: std::sync::Mutex<HashMap<&'static str, Value>>,
    /// Each module's configuration as last configured, by configure method: what
    /// an agent's configure is held to (`crate::seat_protected`).
    baselines: std::sync::Mutex<HashMap<&'static str, Value>>,
    /// The loaded sequence and its series (`sequence.*`).
    sequence: std::sync::Mutex<sequence_methods::Slot>,
    /// Which agent clients took part in each run, and its notes (`run.note`).
    notes: std::sync::Mutex<note_methods::NoteLedger>,
    /// What a sequence's confirm, wait_for and action steps are carried out by.
    sequence_providers: std::sync::RwLock<crate::sequence::Providers>,
    /// The station's instruments, once started (`Service::start_instruments`).
    instruments: std::sync::OnceLock<instrument_methods::Station>,
    /// Off only in a test of what stands behind the instruments' arm gate.
    instrument_gate_off: std::sync::atomic::AtomicBool,
}

fn unix_s() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0)
}

fn unix_ms() -> u128 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis())
        .unwrap_or(0)
}

impl Service {
    pub fn new() -> Arc<Service> {
        Service::with_options(ServiceOptions::default())
    }

    /// The table the service starts with: the one it kept, restored and waiting to
    /// be applied, when it keeps one and the file passes the service's checks;
    /// otherwise the starting table, with the reason the file was not used.
    fn starting_table(opts: &ServiceOptions, stations: &Stations) -> Table {
        let mut table = Table::new();
        if !opts.keep_table {
            return table;
        }
        let ctx = StationContext {
            selection: stations.selected(),
            scan: stations.devices(),
        };
        let problem = match crate::table_keep::read(&opts.data_root, &ctx) {
            Ok(None) => None,
            Ok(Some(kept)) => {
                table.revision = kept.revision;
                table.table = kept.table;
                table.restored = Some(table::Restored {
                    source: "kept",
                    name: crate::table_keep::FILE.into(),
                    at_unix: kept.saved_unix,
                });
                eprintln!(
                    "sds-control: restored the channel table it kept (revision {}, written {}); \
                     it arms nothing until the operator applies it",
                    table.revision,
                    table::utc_words(kept.saved_unix)
                );
                None
            }
            Err(why) => {
                eprintln!("sds-control: {why}; starting with the starting table");
                Some(format!(
                    "{why}; the service started with its starting table."
                ))
            }
        };
        table.keeper = Some(Arc::new(crate::table_keep::Keeper::new(
            opts.data_root.clone(),
            problem,
        )));
        table
    }

    pub fn with_options(opts: ServiceOptions) -> Arc<Service> {
        // The site's ceiling is the station's seat setting, read live, when the
        // service watches one (`RecordOptions::seat`); otherwise the seat is off.
        let site_ceiling: Arc<dyn SiteCeiling> = match &opts.record.seat {
            Some(live) => Arc::new(live.clone()),
            None => Arc::new(SeatOff),
        };
        let (events, _) = broadcast::channel(EVENT_BUFFER);
        let (notify, notices) = mpsc::unbounded_channel();
        let (shock_notify, shock_notices) = mpsc::unbounded_channel();
        let (srs_notify, srs_notices) = mpsc::unbounded_channel();
        let (mimo_shock_notify, mimo_shock_notices) = mpsc::unbounded_channel();
        let (sine_notify, sine_notices) = mpsc::unbounded_channel();
        let (mimo_sine_notify, mimo_sine_notices) = mpsc::unbounded_channel();
        let (mimo_twr_notify, mimo_twr_notices) = mpsc::unbounded_channel();
        let (mixed_notify, mixed_notices) = mpsc::unbounded_channel();
        let (mimo_mixed_notify, mimo_mixed_notices) = mpsc::unbounded_channel();
        let (twr_notify, twr_notices) = mpsc::unbounded_channel();
        let (explorer_notify, explorer_notices) = mpsc::unbounded_channel();
        let (recorder_notify, recorder_notices) = mpsc::unbounded_channel();
        let (playback_notify, playback_notices) = mpsc::unbounded_channel();
        let (modal_test_notify, modal_test_notices) = mpsc::unbounded_channel();
        let stations = Stations::new(opts.scanner.clone());
        let table = Self::starting_table(&opts, &stations);
        Arc::new(Service {
            inner: Mutex::new(Inner {
                session: Session::new(opts.heartbeat, opts.timeout),
                stations,
                table,
                random: None,
                runs: 0,
                mimo: None,
                mimo_runs: 0,
                shock: None,
                shock_runs: 0,
                shock_state_key: String::new(),
                shock_log_sent: (String::new(), 0),
                shock_rows_sent: 0,
                shock_ident_sent: false,
                srs: None,
                srs_runs: 0,
                srs_state_key: String::new(),
                srs_log_sent: (String::new(), 0),
                srs_rows_sent: 0,
                srs_ident_sent: false,
                mimo_shock: None,
                mimo_shock_runs: 0,
                mimo_shock_state_key: String::new(),
                mimo_shock_log_sent: (String::new(), 0),
                mimo_shock_rows_sent: 0,
                mimo_shock_ident_sent: false,
                mimo_sine: None,
                mimo_sine_runs: 0,
                mimo_sine_state_key: String::new(),
                mimo_sine_log_sent: (String::new(), 0),
                mimo_sine_pass_sent: (String::new(), 0),
                mimo_sine_report_sent: String::new(),
                mimo_twr: None,
                mimo_twr_runs: 0,
                mimo_twr_state_key: String::new(),
                mimo_twr_log_sent: (String::new(), 0),
                mimo_twr_rows_sent: 0,
                mimo_twr_ident_sent: false,
                mimo_twr_end_sent: false,
                sine: None,
                sine_runs: 0,
                sine_state_key: String::new(),
                sine_log_sent: (String::new(), 0),
                mixed: None,
                mixed_runs: 0,
                mixed_state_key: String::new(),
                mixed_log_sent: (String::new(), 0),
                mimo_mixed: None,
                mimo_mixed_runs: 0,
                mimo_mixed_state_key: String::new(),
                mimo_mixed_log_sent: (String::new(), 0),
                twr: None,
                twr_runs: 0,
                twr_state_key: String::new(),
                twr_log_sent: (String::new(), 0),
                twr_rows_sent: 0,
                twr_ident_sent: false,
                explorer: None,
                explorer_runs: 0,
                explorer_state_key: String::new(),
                explorer_log_sent: (String::new(), 0),
                recorder: None,
                recorder_runs: 0,
                recorder_state_key: String::new(),
                recorder_log_sent: (String::new(), 0),
                playback: None,
                playback_runs: 0,
                playback_state_key: String::new(),
                playback_log_sent: (String::new(), 0),
                modal_test: None,
                modal_test_runs: 0,
                modal_test_state_key: String::new(),
                modal_test_log_sent: (String::new(), 0),
                sim: SimSlot::default(),
                state_key: String::new(),
                log_sent: (String::new(), 0),
            }),
            opts,
            events,
            seq: AtomicU64::new(0),
            conns: AtomicU64::new(0),
            notify,
            notices: std::sync::Mutex::new(Some(notices)),
            background: AtomicBool::new(false),
            displays: std::sync::Mutex::new(HashMap::new()),
            mimo_displays: std::sync::Mutex::new(HashMap::new()),
            shock_displays: std::sync::Mutex::new(HashMap::new()),
            shock_notify,
            shock_notices: std::sync::Mutex::new(Some(shock_notices)),
            srs_displays: std::sync::Mutex::new(HashMap::new()),
            srs_notify,
            srs_notices: std::sync::Mutex::new(Some(srs_notices)),
            mimo_shock_displays: std::sync::Mutex::new(HashMap::new()),
            mimo_shock_notify,
            mimo_shock_notices: std::sync::Mutex::new(Some(mimo_shock_notices)),
            mimo_sine_displays: std::sync::Mutex::new(HashMap::new()),
            mimo_sine_notify,
            mimo_sine_notices: std::sync::Mutex::new(Some(mimo_sine_notices)),
            mimo_twr_notify,
            mimo_twr_notices: std::sync::Mutex::new(Some(mimo_twr_notices)),
            sine_displays: std::sync::Mutex::new(HashMap::new()),
            sine_notify,
            sine_notices: std::sync::Mutex::new(Some(sine_notices)),
            mixed_displays: std::sync::Mutex::new(HashMap::new()),
            mixed_notify,
            mixed_notices: std::sync::Mutex::new(Some(mixed_notices)),
            mimo_mixed_displays: std::sync::Mutex::new(HashMap::new()),
            mimo_mixed_notify,
            mimo_mixed_notices: std::sync::Mutex::new(Some(mimo_mixed_notices)),
            twr_displays: std::sync::Mutex::new(HashMap::new()),
            mimo_twr_displays: std::sync::Mutex::new(HashMap::new()),
            twr_notify,
            twr_notices: std::sync::Mutex::new(Some(twr_notices)),
            explorer_displays: std::sync::Mutex::new(HashMap::new()),
            explorer_notify,
            explorer_notices: std::sync::Mutex::new(Some(explorer_notices)),
            recorder_displays: std::sync::Mutex::new(HashMap::new()),
            recorder_notify,
            recorder_notices: std::sync::Mutex::new(Some(recorder_notices)),
            recorder_signal: std::sync::Mutex::new(None),
            playback_notify,
            playback_notices: std::sync::Mutex::new(Some(playback_notices)),
            modal_test_notify,
            modal_test_notices: std::sync::Mutex::new(Some(modal_test_notices)),
            catalog: Arc::new(std::sync::Mutex::new(None)),
            closing: AtomicBool::new(false),
            drive_gate: tokio::sync::RwLock::new(()),
            seat_serial: tokio::sync::Mutex::new(()),
            peers: std::sync::Mutex::new(HashMap::new()),
            people_gone: std::sync::Mutex::new(Some(Instant::now())),
            site_ceiling: std::sync::RwLock::new(site_ceiling),
            baselines: std::sync::Mutex::new(HashMap::new()),
            checks: std::sync::Mutex::new(HashMap::new()),
            sequence: std::sync::Mutex::new(sequence_methods::Slot::default()),
            notes: std::sync::Mutex::new(note_methods::NoteLedger::default()),
            sequence_providers: std::sync::RwLock::new(Default::default()),
            instruments: std::sync::OnceLock::new(),
            instrument_gate_off: std::sync::atomic::AtomicBool::new(false),
        })
    }

    /// Subscribe to event frames.
    pub fn subscribe(&self) -> broadcast::Receiver<Arc<Out>> {
        self.events.subscribe()
    }

    /// A new connection's identity.
    pub fn connect(&self, peer: String) -> Conn {
        self.connect_as(peer, None)
    }

    /// A new connection's identity, as the agent client `agent` (`None`: a person).
    /// Only the listener a connection arrived on says which it is.
    pub fn connect_as(&self, peer: String, agent: Option<AgentClient>) -> Conn {
        let conn = Conn {
            id: self.conns.fetch_add(1, Ordering::Relaxed) + 1,
            peer,
            agent,
        };
        self.peers().insert(
            conn.id,
            Peer {
                agent: conn.agent.clone(),
                addr: conn.peer.clone(),
            },
        );
        if conn.agent.is_none() {
            *self.people_gone() = None;
        }
        conn
    }

    fn emit(&self, topic: &str, data: Value) {
        let seq = self.seq.fetch_add(1, Ordering::Relaxed);
        let msg = protocol::event(topic, seq, data);
        let _ = self.events.send(Arc::new(Out::Text(msg.to_string())));
    }

    /// A `random.live` frame, for the connections on the default subscription.
    fn emit_live(&self, data: Value, arrays: &Arrays) {
        let seq = self.seq.fetch_add(1, Ordering::Relaxed);
        match codec::encode(&protocol::event("random.live", seq, data), arrays) {
            Ok(frame) => {
                let _ = self.events.send(Arc::new(Out::Live(frame)));
            }
            Err(e) => eprintln!("sds-control: random.live frame not encoded: {e}"),
        }
    }

    fn emit_binary(&self, topic: &str, data: Value, arrays: &Arrays) {
        let seq = self.seq.fetch_add(1, Ordering::Relaxed);
        match codec::encode(&protocol::event(topic, seq, data), arrays) {
            // No subscribers is not an error: the run goes on unwatched.
            Ok(frame) => {
                let _ = self.events.send(Arc::new(Out::Binary(frame)));
            }
            Err(e) => eprintln!("sds-control: {topic} frame not encoded: {e}"),
        }
    }

    fn displays(&self) -> std::sync::MutexGuard<'_, HashMap<ConnId, Display>> {
        match self.displays.lock() {
            Ok(d) => d,
            Err(p) => p.into_inner(),
        }
    }

    /// Whether connection `conn` has a subscription of its own to `feed`.
    pub fn subscribed(&self, conn: ConnId, feed: Feed) -> bool {
        match feed {
            Feed::Random => self.displays().contains_key(&conn),
            Feed::Mimo => self.mimo_displays().contains_key(&conn),
            Feed::Shock => self.shock_displays().contains_key(&conn),
            Feed::Srs => self.srs_displays().contains_key(&conn),
            Feed::MimoShock => self.mimo_shock_displays().contains_key(&conn),
            Feed::Sine => self.sine_displays().contains_key(&conn),
            Feed::MimoSine => self.mimo_sine_displays().contains_key(&conn),
            Feed::Mixed => self.mixed_displays().contains_key(&conn),
            Feed::MimoMixed => self.mimo_mixed_displays().contains_key(&conn),
            Feed::Twr => self.twr_displays().contains_key(&conn),
            Feed::MimoTwr => self.mimo_twr_displays().contains_key(&conn),
            Feed::Explorer => self.explorer_displays().contains_key(&conn),
            Feed::Recorder => self.recorder_displays().contains_key(&conn),
        }
    }

    /// One `random.data` frame of `v` for connection `conn`.
    fn emit_data(&self, conn: ConnId, v: &RunView, sub: &Subscription) {
        let mut arrays = Arrays::new();
        let data = subscribe::data_json(v, sub, &mut arrays);
        let seq = self.seq.fetch_add(1, Ordering::Relaxed);
        match codec::encode(&protocol::event("random.data", seq, data), &arrays) {
            Ok(frame) => {
                let _ = self
                    .events
                    .send(Arc::new(Out::To(conn, Feed::Random, frame)));
            }
            Err(e) => eprintln!("sds-control: random.data frame not encoded: {e}"),
        }
    }

    /// `random.subscribe`: replace `conn`'s subscription, and send it the run's
    /// latest data at once when the run has streamed.
    async fn random_subscribe(
        &self,
        conn: &Conn,
        params: &Map<String, Value>,
    ) -> Result<Value, MethodError> {
        let sub = subscribe::parse(params)?.map(Arc::new);
        let result = subscribe::result_json(sub.as_deref());
        match &sub {
            None => {
                self.displays().remove(&conn.id);
            }
            Some(sub) => {
                self.displays().insert(
                    conn.id,
                    Display {
                        sub: sub.clone(),
                        last: None,
                    },
                );
                let run = self.inner.lock().await.random.clone();
                if let Some(run) = run {
                    let v = run.view();
                    if v.streaming {
                        let v = run.live_view(v);
                        self.emit_data(conn.id, &v, sub);
                        if let Some(d) = self.displays().get_mut(&conn.id) {
                            d.last = Some(Instant::now());
                        }
                    }
                }
            }
        }
        Ok(result)
    }

    fn session_changed(&self, inner: &Inner) {
        self.sync_seat_closing(inner);
        self.notes_tick(inner);
        self.sequence_seat_check(inner);
        let live = inner.any_live();
        let seq = self.seq.fetch_add(1, Ordering::Relaxed);
        let _ = self.events.send(Arc::new(Out::Session {
            seq,
            holder: inner.session.holder_conn(),
            controller: inner.session.controller_view(),
            orphan_s: protocol::opt_num(inner.session.orphan_s(Instant::now(), live)),
            seat: Box::new(self.seat_members(inner)),
        }));
    }

    fn station_changed(&self, inner: &Inner) {
        self.emit("station.changed", inner.stations.list());
        self.emit("channels.changed", inner.table.get(&inner.ctx()));
    }

    /// Start the background tasks (the run watcher and the orphan clock). Idempotent.
    pub fn start_background(self: &Arc<Self>) {
        if self.background.swap(true, Ordering::SeqCst) {
            return;
        }
        let notices = self.notices.lock().ok().and_then(|mut n| n.take());
        if let Some(mut notices) = notices {
            let svc = self.clone();
            tokio::spawn(async move {
                while let Some((run_id, view)) = notices.recv().await {
                    svc.run_changed(&run_id, view).await;
                }
            });
        }
        let shock_notices = self.shock_notices.lock().ok().and_then(|mut n| n.take());
        if let Some(mut notices) = shock_notices {
            let svc = self.clone();
            tokio::spawn(async move {
                while let Some((run_id, view)) = notices.recv().await {
                    svc.shock_changed(&run_id, &view).await;
                }
            });
        }
        let srs_notices = self.srs_notices.lock().ok().and_then(|mut n| n.take());
        if let Some(mut notices) = srs_notices {
            let svc = self.clone();
            tokio::spawn(async move {
                while let Some((run_id, view)) = notices.recv().await {
                    svc.srs_changed(&run_id, &view).await;
                }
            });
        }
        let ms_notices = self
            .mimo_shock_notices
            .lock()
            .ok()
            .and_then(|mut n| n.take());
        if let Some(mut notices) = ms_notices {
            let svc = self.clone();
            tokio::spawn(async move {
                while let Some((run_id, view)) = notices.recv().await {
                    svc.mimo_shock_changed(&run_id, &view).await;
                }
            });
        }
        let mtwr_notices = self.mimo_twr_notices.lock().ok().and_then(|mut n| n.take());
        if let Some(mut notices) = mtwr_notices {
            let svc = self.clone();
            tokio::spawn(async move {
                while let Some((run_id, view)) = notices.recv().await {
                    svc.mimo_twr_changed(&run_id, &view).await;
                }
            });
        }
        let msine_notices = self
            .mimo_sine_notices
            .lock()
            .ok()
            .and_then(|mut n| n.take());
        if let Some(mut notices) = msine_notices {
            let svc = self.clone();
            tokio::spawn(async move {
                while let Some((run_id, _view)) = notices.recv().await {
                    svc.mimo_sine_changed(&run_id).await;
                }
            });
        }
        let sine_notices = self.sine_notices.lock().ok().and_then(|mut n| n.take());
        if let Some(mut notices) = sine_notices {
            let svc = self.clone();
            tokio::spawn(async move {
                while let Some((run_id, _view)) = notices.recv().await {
                    svc.sine_changed(&run_id).await;
                }
            });
        }
        let mixed_notices = self.mixed_notices.lock().ok().and_then(|mut n| n.take());
        if let Some(mut notices) = mixed_notices {
            let svc = self.clone();
            tokio::spawn(async move {
                while let Some((run_id, _view)) = notices.recv().await {
                    svc.mixed_changed(&run_id).await;
                }
            });
        }
        let mimo_mixed_notices = self
            .mimo_mixed_notices
            .lock()
            .ok()
            .and_then(|mut n| n.take());
        if let Some(mut notices) = mimo_mixed_notices {
            let svc = self.clone();
            tokio::spawn(async move {
                while let Some((run_id, _view)) = notices.recv().await {
                    svc.mimo_mixed_changed(&run_id).await;
                }
            });
        }
        let twr_notices = self.twr_notices.lock().ok().and_then(|mut n| n.take());
        if let Some(mut notices) = twr_notices {
            let svc = self.clone();
            tokio::spawn(async move {
                while let Some((run_id, view)) = notices.recv().await {
                    svc.twr_changed(&run_id, &view).await;
                }
            });
        }
        let explorer_notices = self.explorer_notices.lock().ok().and_then(|mut n| n.take());
        if let Some(mut notices) = explorer_notices {
            let svc = self.clone();
            tokio::spawn(async move {
                while let Some((run_id, view)) = notices.recv().await {
                    svc.explorer_changed(&run_id, &view).await;
                }
            });
        }
        let playback_notices = self.playback_notices.lock().ok().and_then(|mut n| n.take());
        if let Some(mut notices) = playback_notices {
            let svc = self.clone();
            tokio::spawn(async move {
                while let Some((run_id, view)) = notices.recv().await {
                    svc.playback_changed(&run_id, &view).await;
                }
            });
        }
        let modal_test_notices = self
            .modal_test_notices
            .lock()
            .ok()
            .and_then(|mut n| n.take());
        if let Some(mut notices) = modal_test_notices {
            let svc = self.clone();
            tokio::spawn(async move {
                while let Some((run_id, view)) = notices.recv().await {
                    svc.modal_test_changed(&run_id, &view).await;
                }
            });
        }
        let recorder_notices = self.recorder_notices.lock().ok().and_then(|mut n| n.take());
        if let Some(mut notices) = recorder_notices {
            let svc = self.clone();
            tokio::spawn(async move {
                while let Some((run_id, view)) = notices.recv().await {
                    svc.recorder_changed(&run_id, &view).await;
                }
            });
        }
        let svc = self.clone();
        tokio::spawn(async move {
            let mut tick = tokio::time::interval(Duration::from_millis(100));
            tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
            loop {
                tick.tick().await;
                svc.orphan_clock().await;
            }
        });
        if self.opts.record.notify != crate::notify::Notifier::none() {
            let svc = self.clone();
            tokio::spawn(async move {
                let mut tick = tokio::time::interval(Duration::from_millis(500));
                tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
                loop {
                    tick.tick().await;
                    svc.notify_reports().await;
                }
            });
        }
    }

    /// A run published `v`: send `random.state` if what it shows changed, and the
    /// run's new log entries.
    async fn run_changed(&self, run_id: &str, v: Arc<RunView>) {
        let mut inner = self.inner.lock().await;
        let Some(run) = inner.random.clone() else {
            return;
        };
        if run.id != run_id {
            return;
        }
        let v = run.shown(v);
        let key = view::state_key(Some(&v));
        if key != inner.state_key {
            inner.state_key = key;
            self.emit("random.state", view::state_json(Some(&v)));
        }
        let since = if inner.log_sent.0 == run.id {
            inner.log_sent.1
        } else {
            0
        };
        let (entries, next) = run.log_since(since);
        inner.log_sent = (run.id.clone(), next);
        if !entries.is_empty() {
            self.emit(
                "random.log",
                json!({
                    "run_id": run.id,
                    "entries": entries.iter().map(|e| e.to_json()).collect::<Vec<_>>(),
                }),
            );
        }
    }

    /// Run the orphan clock: give up an absent seat, and safe-stop an unattended run.
    async fn orphan_clock(&self) {
        let mut inner = self.inner.lock().await;
        self.notes_tick(&inner);
        let live = inner.any_live();
        let open = self.open_conns();
        let agent_held = inner
            .session
            .agent_seat()
            .map(|a| seat_methods::agent_name(&a.client));
        let e = inner
            .session
            .expire_with(Instant::now(), live, &|c| open.contains(&c));
        if let Some(agent) = agent_held.as_deref().filter(|_| e.changed) {
            // An absent agent's timeout ran out: the seat went back to the person.
            let to = inner
                .session
                .holder_conn()
                .map(|c| inner.session.client_name(c, ""));
            self.tell_returned(agent, to.as_deref(), "stayed away past its timeout");
            self.seat_returned(&inner);
        }
        if e.changed {
            self.session_changed(&inner);
        }
        self.seat_tick(&mut inner, live, &open);
        let starting = self.hand_off_void(&mut inner, "the service");
        if e.safe_stop || starting {
            self.safe_stop_all(inner, crate::session::ORPHAN_BY).await;
        }
    }

    /// The safe stop of every live run, as when nobody holds control: `by` names
    /// who stopped them in the runs' logs. Takes the lock on the service's state and
    /// lets it go before it waits on the runs.
    async fn safe_stop_all(&self, inner: tokio::sync::MutexGuard<'_, Inner>, by: &str) {
        if let Some(m) = inner.mimo.clone() {
            if m.is_live() {
                m.stop(crate::mimo::driver::StopOutcome::SafeStop, by);
            }
        }
        let shock = inner.shock.clone().filter(|s| s.view().state.is_live());
        let srs = inner.srs.clone().filter(|s| s.view().state.is_live());
        let mshock = inner
            .mimo_shock
            .clone()
            .filter(|s| s.view().state.is_live());
        let sine = inner.sine.clone().filter(|s| s.view().state.is_live());
        let msine = inner.mimo_sine.clone().filter(|s| s.view().state.is_live());
        let mtwr = inner.mimo_twr.clone().filter(|s| s.view().state.is_live());
        let mixed = inner.mixed.clone().filter(|s| s.view().state.is_live());
        let mmixed = inner
            .mimo_mixed
            .clone()
            .filter(|s| s.view().state.is_live());
        let twr = inner.twr.clone().filter(|s| s.view().state.is_live());
        let explorer = inner.explorer.clone().filter(|s| s.view().state.is_live());
        let recorder = inner.recorder.clone().filter(|s| s.view().state.is_live());
        let playback = inner.playback.clone().filter(|s| s.view().state.is_live());
        let modal = inner.modal_test.clone().filter(|s| s.view().is_live());
        let random = inner.random.clone();
        drop(inner);
        if let Some(s) = msine {
            mimo_sine_methods::stop_mimo_sine(&s, Some("safe_stop"), by.into(), false).await;
        }
        if let Some(s) = mtwr {
            mimo_twr_methods::stop_mimo_twr(&s, Some("safe_stop"), by.into(), false).await;
        }
        if let Some(s) = playback {
            playback_methods::stop_playback(&s, by.into());
        }
        if let Some(s) = modal {
            modal_test_methods::end_modal_test(&s, by.into());
        }
        if let Some(s) = recorder {
            recorder_methods::stop_recorder(&s, false, "safe_stop", by.into());
        }
        if let Some(s) = explorer {
            explorer_methods::stop_explorer(
                &s,
                hertzforge_explorer_host::StopCause::SafeStop,
                by.into(),
            );
        }
        if let Some(s) = twr {
            twr_methods::stop_twr(&s, Some("safe_stop"), by.into(), false).await;
        }
        if let Some(s) = mmixed {
            mimo_mixed_methods::stop_mimo_mixed(&s, Some("safe_stop"), by.into(), false).await;
        }
        if let Some(s) = mixed {
            mixed_methods::stop_mixed(&s, Some("safe_stop"), by.into(), false).await;
        }
        if let Some(s) = sine {
            sine_methods::stop_sine(&s, Some("safe_stop"), by.into(), false).await;
        }
        if let Some(s) = shock {
            shock_methods::stop_shock(&s, Some("safe_stop"), by.into(), false).await;
        }
        if let Some(s) = srs {
            srs_methods::stop_srs(&s, Some("safe_stop"), by.into(), false).await;
        }
        if let Some(s) = mshock {
            mimo_shock_methods::stop_mimo_shock(&s, Some("safe_stop"), by.into(), false).await;
        }
        if let Some(run) = random {
            stop_run(&run, "safe_stop", by.into(), false).await;
        }
    }

    /// Shut down: the process has been told to stop (a signal, or its parent closing
    /// standard input; `main.rs`). From here on every method that could start or raise
    /// a drive is refused, and one already under way finishes first. A live Random run
    /// then ends with the controlled stop, the path of the safe stop (the level ramps
    /// down over the run's shutdown ramp while the loop drives; never an abort). Should
    /// the run still be live well after its ramp, it is aborted, as `random.abort`
    /// would. This returns only once no run is live, so the process can exit with
    /// nothing driving and every station released; connections are served throughout,
    /// so each screen sees the run end and keeps Stop and Abort. The result says what
    /// was stopped, for the log.
    pub async fn shutdown(&self) -> Option<String> {
        self.closing.store(true, Ordering::SeqCst);
        drop(self.drive_gate.write().await);
        let mixed = self.inner.lock().await.mixed.clone();
        let mixed_said = match mixed.filter(|s| s.view().state.is_live()) {
            None => None,
            Some(s) => {
                mixed_methods::stop_mixed(&s, Some("safe_stop"), rrun::SHUTDOWN_BY.into(), true)
                    .await;
                let asked = Instant::now();
                let patience = mixed_methods::shutdown_patience(&s);
                while s.view().state.is_live() {
                    if asked.elapsed() > patience {
                        mixed_methods::stop_mixed(&s, None, rrun::SHUTDOWN_BY.into(), true).await;
                        break;
                    }
                    tokio::time::sleep(SHUTDOWN_POLL).await;
                }
                let v = s.view();
                Some(match &v.end {
                    Some(end) => format!("run {} ended ({}): {}", s.id, end.outcome, end.message),
                    None => format!("run {} ended", s.id),
                })
            }
        };
        let mmixed = self.inner.lock().await.mimo_mixed.clone();
        let mmixed_said = match mmixed.filter(|s| s.view().state.is_live()) {
            None => None,
            Some(s) => {
                mimo_mixed_methods::stop_mimo_mixed(
                    &s,
                    Some("safe_stop"),
                    rrun::SHUTDOWN_BY.into(),
                    true,
                )
                .await;
                let asked = Instant::now();
                let patience = mimo_mixed_methods::shutdown_patience(&s);
                while s.view().state.is_live() {
                    if asked.elapsed() > patience {
                        mimo_mixed_methods::stop_mimo_mixed(
                            &s,
                            None,
                            rrun::SHUTDOWN_BY.into(),
                            true,
                        )
                        .await;
                        break;
                    }
                    tokio::time::sleep(SHUTDOWN_POLL).await;
                }
                let v = s.view();
                Some(match &v.end {
                    Some(end) => format!("run {} ended ({}): {}", s.id, end.outcome, end.message),
                    None => format!("run {} ended", s.id),
                })
            }
        };
        let playback = self.inner.lock().await.playback.clone();
        // A Playback run takes its controlled stop, the shared ramp. Should it still be
        // live well after, it is aborted.
        let playback_said = match playback.filter(|s| s.view().state.is_live()) {
            None => None,
            Some(s) => {
                playback_methods::stop_playback(&s, rrun::SHUTDOWN_BY.into());
                let asked = Instant::now();
                let patience = playback_methods::wait_for(&s);
                let mut aborted = false;
                while s.view().state.is_live() {
                    if !aborted && asked.elapsed() > patience {
                        aborted = true;
                        playback_methods::abort_playback(&s, rrun::SHUTDOWN_BY.into());
                    }
                    if asked.elapsed() > patience + Duration::from_secs(5) {
                        break;
                    }
                    tokio::time::sleep(SHUTDOWN_POLL).await;
                }
                let v = s.view();
                Some(match &v.end {
                    Some(end) => format!("run {} ended ({}): {}", s.id, end.outcome, end.message),
                    None => format!("run {} ended", s.id),
                })
            }
        };
        let modal = self.inner.lock().await.modal_test.clone();
        // A Modal Test takes its controlled end (in shaker mode the shared stop ramp).
        // Should it still be live well after, it is aborted.
        let modal_said = match modal.filter(|s| s.view().is_live()) {
            None => None,
            Some(s) => {
                modal_test_methods::end_modal_test(&s, rrun::SHUTDOWN_BY.into());
                let asked = Instant::now();
                let patience = modal_test_methods::wait_for(&s);
                let mut aborted = false;
                while s.view().is_live() {
                    if !aborted && asked.elapsed() > patience {
                        aborted = true;
                        modal_test_methods::abort_modal_test(&s, rrun::SHUTDOWN_BY.into());
                    }
                    if asked.elapsed() > patience + Duration::from_secs(5) {
                        break;
                    }
                    tokio::time::sleep(SHUTDOWN_POLL).await;
                }
                let v = s.view();
                Some(match &v.end {
                    Some(end) => format!("run {} ended ({}): {}", s.id, end.outcome, end.message),
                    None => format!("run {} ended", s.id),
                })
            }
        };
        let (random, sim, shock, srs, sine, twr, explorer, recorder) = {
            let inner = self.inner.lock().await;
            (
                inner.random.clone(),
                inner.sim.run.clone(),
                inner.shock.clone(),
                inner.srs.clone(),
                inner.sine.clone(),
                inner.twr.clone(),
                inner.explorer.clone(),
                inner.recorder.clone(),
            )
        };
        // A Recorder run takes its controlled stop: acquisition ends at the next batch
        // and every recording is finalized. Should it still be live ten seconds later,
        // it is aborted.
        let recorder_said = match recorder.filter(|s| s.view().state.is_live()) {
            None => None,
            Some(s) => {
                recorder_methods::stop_recorder(&s, false, "shutdown", rrun::SHUTDOWN_BY.into());
                let asked = Instant::now();
                let mut aborted = false;
                while s.view().state.is_live() {
                    if !aborted && asked.elapsed() > recorder_methods::SHUTDOWN_PATIENCE {
                        aborted = true;
                        recorder_methods::stop_recorder(
                            &s,
                            true,
                            "shutdown",
                            rrun::SHUTDOWN_BY.into(),
                        );
                    }
                    tokio::time::sleep(SHUTDOWN_POLL).await;
                }
                let v = s.view();
                Some(match &v.end {
                    Some(end) => format!("run {} ended ({}): {}", s.id, end.outcome, end.message),
                    None => format!("run {} ended", s.id),
                })
            }
        };
        // An Explorer run takes its controlled stop, the ramp at its drive slew.
        // Should it still be live well after (twice its stop, at least ten seconds),
        // it is aborted.
        let explorer_said = match explorer.filter(|s| s.view().state.is_live()) {
            None => None,
            Some(s) => {
                explorer_methods::stop_explorer(
                    &s,
                    hertzforge_explorer_host::StopCause::Shutdown,
                    rrun::SHUTDOWN_BY.into(),
                );
                let asked = Instant::now();
                let patience = explorer_methods::wait_for(&s);
                while s.view().state.is_live() {
                    if asked.elapsed() > patience {
                        let host = s.host.clone();
                        let _ = tokio::task::spawn_blocking(move || host.abort("shutdown")).await;
                        tokio::time::sleep(Duration::from_millis(200)).await;
                        break;
                    }
                    tokio::time::sleep(SHUTDOWN_POLL).await;
                }
                let v = s.view();
                Some(match &v.end {
                    Some(end) => format!("run {} ended ({}): {}", s.id, end.outcome, end.message),
                    None => format!("run {} ended", s.id),
                })
            }
        };
        // A TWR run takes its controlled stop: nothing more plays, and a play in
        // flight is cancelled at its next block and brought to rest. Should it still
        // be live well after, it is aborted.
        let twr_said = match twr.filter(|s| s.view().state.is_live()) {
            None => None,
            Some(s) => {
                twr_methods::stop_twr(&s, Some("safe_stop"), rrun::SHUTDOWN_BY.into(), true).await;
                let asked = Instant::now();
                let patience = twr_methods::wait_for(&s);
                while s.view().state.is_live() {
                    if asked.elapsed() > patience {
                        twr_methods::stop_twr(&s, None, rrun::SHUTDOWN_BY.into(), true).await;
                        break;
                    }
                    tokio::time::sleep(SHUTDOWN_POLL).await;
                }
                let v = s.view();
                Some(match &v.end {
                    Some(end) => format!("run {} ended ({}): {}", s.id, end.outcome, end.message),
                    None => format!("run {} ended", s.id),
                })
            }
        };
        // A Sine run takes its controlled stop, the 120 dB/s ramp. Should it still
        // be live well after the ramp (at least ten seconds, three batches and twice
        // its stop), it is aborted.
        let sine_said = match sine.filter(|s| s.view().state.is_live()) {
            None => None,
            Some(s) => {
                sine_methods::stop_sine(&s, Some("safe_stop"), rrun::SHUTDOWN_BY.into(), true)
                    .await;
                let asked = Instant::now();
                let patience = sine_methods::shutdown_patience(&s);
                while s.view().state.is_live() {
                    if asked.elapsed() > patience {
                        let _ = writeln!(
                            std::io::stderr(),
                            "sds-control: run {} is still live {} s after its controlled stop; \
                             aborting it",
                            s.id,
                            patience.as_secs()
                        );
                        sine_methods::stop_sine(&s, None, rrun::SHUTDOWN_BY.into(), true).await;
                        break;
                    }
                    tokio::time::sleep(SHUTDOWN_POLL).await;
                }
                let v = s.view();
                Some(match &v.end {
                    Some(end) => format!("run {} ended ({}): {}", s.id, end.outcome, end.message),
                    None => format!("run {} ended", s.id),
                })
            }
        };
        // A MIMO Sine run takes its controlled stop, the 120 dB/s ramp on every
        // drive at once. Should it still be live well after the ramp, it is
        // aborted.
        let msine = self.inner.lock().await.mimo_sine.clone();
        let msine_said = match msine.filter(|s| s.view().state.is_live()) {
            None => None,
            Some(s) => {
                mimo_sine_methods::stop_mimo_sine(
                    &s,
                    Some("safe_stop"),
                    rrun::SHUTDOWN_BY.into(),
                    true,
                )
                .await;
                let asked = Instant::now();
                let patience = mimo_sine_methods::shutdown_patience(&s);
                while s.view().state.is_live() {
                    if asked.elapsed() > patience {
                        mimo_sine_methods::stop_mimo_sine(&s, None, rrun::SHUTDOWN_BY.into(), true)
                            .await;
                        break;
                    }
                    tokio::time::sleep(SHUTDOWN_POLL).await;
                }
                let v = s.view();
                Some(match &v.end {
                    Some(end) => format!("run {} ended ({}): {}", s.id, end.outcome, end.message),
                    None => format!("run {} ended", s.id),
                })
            }
        };
        // A MIMO TWR run takes its controlled stop: the play in flight plays to
        // its end, then the station is parked. Should it still be live well
        // after that, it is aborted.
        let mtwr = self.inner.lock().await.mimo_twr.clone();
        let mtwr_said = match mtwr.filter(|s| s.view().state.is_live()) {
            None => None,
            Some(s) => {
                mimo_twr_methods::stop_mimo_twr(
                    &s,
                    Some("safe_stop"),
                    rrun::SHUTDOWN_BY.into(),
                    true,
                )
                .await;
                let asked = Instant::now();
                let patience = mimo_twr_methods::shutdown_patience(&s);
                while s.view().state.is_live() {
                    if asked.elapsed() > patience {
                        mimo_twr_methods::stop_mimo_twr(&s, None, rrun::SHUTDOWN_BY.into(), true)
                            .await;
                        break;
                    }
                    tokio::time::sleep(SHUTDOWN_POLL).await;
                }
                let v = s.view();
                Some(match &v.end {
                    Some(end) => format!("run {} ended ({}): {}", s.id, end.outcome, end.message),
                    None => format!("run {} ended", s.id),
                })
            }
        };
        // A MIMO Shock run takes its controlled stop the same way.
        let mshock = self.inner.lock().await.mimo_shock.clone();
        let mshock_said = match mshock.filter(|s| s.view().state.is_live()) {
            None => None,
            Some(s) => {
                mimo_shock_methods::stop_mimo_shock(
                    &s,
                    Some("safe_stop"),
                    rrun::SHUTDOWN_BY.into(),
                    true,
                )
                .await;
                let asked = Instant::now();
                while s.view().state.is_live() {
                    if asked.elapsed() > Duration::from_secs(30) {
                        mimo_shock_methods::stop_mimo_shock(
                            &s,
                            None,
                            rrun::SHUTDOWN_BY.into(),
                            true,
                        )
                        .await;
                        break;
                    }
                    tokio::time::sleep(SHUTDOWN_POLL).await;
                }
                let v = s.view();
                Some(match &v.end {
                    Some(end) => format!("run {} ended ({}): {}", s.id, end.outcome, end.message),
                    None => format!("run {} ended", s.id),
                })
            }
        };
        // An SRS shock run takes its controlled stop the same way.
        let srs_said = match srs.filter(|s| s.view().state.is_live()) {
            None => None,
            Some(s) => {
                srs_methods::stop_srs(&s, Some("safe_stop"), rrun::SHUTDOWN_BY.into(), true).await;
                let asked = Instant::now();
                while s.view().state.is_live() {
                    if asked.elapsed() > Duration::from_secs(30) {
                        srs_methods::stop_srs(&s, None, rrun::SHUTDOWN_BY.into(), true).await;
                        break;
                    }
                    tokio::time::sleep(SHUTDOWN_POLL).await;
                }
                let v = s.view();
                Some(match &v.end {
                    Some(end) => format!("run {} ended ({}): {}", s.id, end.outcome, end.message),
                    None => format!("run {} ended", s.id),
                })
            }
        };
        // A classical shock run takes its controlled stop: nothing more fires, the
        // pulse in flight finishes. Should it still be live well after, it is aborted.
        let shock_said = match shock.filter(|s| s.view().state.is_live()) {
            None => None,
            Some(s) => {
                shock_methods::stop_shock(&s, Some("safe_stop"), rrun::SHUTDOWN_BY.into(), true)
                    .await;
                let asked = Instant::now();
                while s.view().state.is_live() {
                    if asked.elapsed() > Duration::from_secs(30) {
                        shock_methods::stop_shock(&s, None, rrun::SHUTDOWN_BY.into(), true).await;
                        break;
                    }
                    tokio::time::sleep(SHUTDOWN_POLL).await;
                }
                let v = s.view();
                Some(match &v.end {
                    Some(end) => format!("run {} ended ({}): {}", s.id, end.outcome, end.message),
                    None => format!("run {} ended", s.id),
                })
            }
        };
        // A `sim.*` demonstration run is simulated end to end; it is stopped so the
        // process ends tidily.
        if let Some(sim) = sim.filter(|r| !r.is_finished()) {
            sim.request_stop();
            let _ = tokio::task::spawn_blocking(move || sim.wait(STOP_WAIT)).await;
        }
        let Some(run) = random.filter(|r| r.view().state.is_live()) else {
            return shock_said
                .or(srs_said)
                .or(mshock_said)
                .or(msine_said)
                .or(mtwr_said)
                .or(sine_said)
                .or(mixed_said)
                .or(mmixed_said)
                .or(twr_said)
                .or(explorer_said)
                .or(recorder_said)
                .or(playback_said)
                .or(modal_said);
        };
        let ramp_s = rconfig::parse(&run.config)
            .map_or(rconfig::Control::default().shutdown_ramp_s, |c| {
                c.control.shutdown_ramp_s
            });
        let patience = wait_for(&run) + Duration::from_secs_f64(2.0 * ramp_s.max(0.0));
        stop_run(&run, "safe_stop", rrun::SHUTDOWN_BY.into(), true).await;
        let asked = Instant::now();
        let mut aborted = false;
        while run.view().state.is_live() {
            if !aborted && asked.elapsed() > patience {
                aborted = true;
                // Not `eprintln!`: once a parent has gone, its end of a pipe on
                // standard error may be closed, and that would panic here.
                let _ = writeln!(
                    std::io::stderr(),
                    "sds-control: run {} is still live {} s after its controlled stop; \
                     aborting it",
                    run.id,
                    patience.as_secs()
                );
                run.ended_by(rrun::SHUTDOWN_BY);
                run.signal(ABORT);
                let _ = run
                    .ask(
                        |reply| Cmd::Abort {
                            by: rrun::SHUTDOWN_BY.into(),
                            reply,
                        },
                        wait_for(&run),
                    )
                    .await;
            }
            tokio::time::sleep(SHUTDOWN_POLL).await;
        }
        let v = run.view();
        Some(match &v.end {
            Some(end) => format!("run {} ended ({}): {}", run.id, end.outcome, end.message),
            None => format!("run {} ended", run.id),
        })
    }

    /// The connection went: with a goodbye (a clean close) control is free at once;
    /// without one, the seat is kept for the timeout.
    pub async fn disconnected(&self, conn: &Conn, goodbye: bool) {
        {
            let mut peers = self.peers();
            peers.remove(&conn.id);
            if !peers.values().any(|p| p.agent.is_none()) {
                self.people_gone().get_or_insert_with(Instant::now);
            }
        }
        self.displays().remove(&conn.id);
        self.mimo_displays().remove(&conn.id);
        self.shock_displays().remove(&conn.id);
        self.srs_displays().remove(&conn.id);
        self.mimo_shock_displays().remove(&conn.id);
        self.mimo_sine_displays().remove(&conn.id);
        self.sine_displays().remove(&conn.id);
        self.mixed_displays().remove(&conn.id);
        self.mimo_mixed_displays().remove(&conn.id);
        self.twr_displays().remove(&conn.id);
        self.mimo_twr_displays().remove(&conn.id);
        self.explorer_displays().remove(&conn.id);
        self.recorder_displays().remove(&conn.id);
        let mut inner = self.inner.lock().await;
        inner.session.mark_gone(conn.id);
        if inner.session.holder_conn() == Some(conn.id) {
            // Nobody holds control now: a TWR run starts no new play until control
            // is claimed again (or the orphan clock stops it).
            if let Some(s) = &inner.twr {
                if s.view().state.is_live() {
                    s.hold(true);
                    let name = inner.session.client_name(conn.id, &conn.peer);
                    s.shared.add_log_data(
                        "note",
                        format!("{name} left control; new plays are held"),
                        Some(json!({"action": "hold", "by": name})),
                    );
                }
            }
            if let Some(s) = &inner.srs {
                if s.view().state.is_live() {
                    s.hold(true);
                    let name = inner.session.client_name(conn.id, &conn.peer);
                    s.shared.add_log_data(
                        "note",
                        format!("{name} left control; firing is held"),
                        Some(json!({"action": "hold", "by": name})),
                    );
                }
            }
            if let Some(s) = &inner.mimo_shock {
                if s.view().state.is_live() {
                    s.hold(true);
                    let name = inner.session.client_name(conn.id, &conn.peer);
                    s.shared
                        .add_log("note", format!("{name} left control; firing is held"));
                }
            }
            if let Some(s) = &inner.mimo_twr {
                if s.view().state.is_live() {
                    s.hold(true);
                    let name = inner.session.client_name(conn.id, &conn.peer);
                    s.shared.add_log(
                        "note",
                        format!("{name} left control; the next play is held"),
                    );
                }
            }
            // Nobody holds control now: a classical shock run fires nothing more
            // until control is claimed again (or the orphan clock stops it).
            if let Some(s) = &inner.shock {
                if s.view().state.is_live() {
                    s.hold(true);
                    let name = inner.session.client_name(conn.id, &conn.peer);
                    s.shared.add_log_data(
                        "note",
                        format!("{name} left control; firing is held"),
                        Some(json!({"action": "hold", "by": name})),
                    );
                }
            }
            if let Some(m) = &inner.mimo {
                let name = inner.session.client_name(conn.id, &conn.peer);
                let how = if goodbye {
                    "closed its connection"
                } else {
                    "went without a goodbye"
                };
                m.controller_lost(&format!("{name} {how}"));
            }
            // The continuous modules keep driving with nobody in control until the
            // orphan clock stops them. Their logs said nothing until that stop, 30 s
            // later (bench S6, sine-0007, 2026-12-04), so the record could not show
            // when control was lost or by whom.
            let name = inner.session.client_name(conn.id, &conn.peer);
            let how = if goodbye {
                "closed its connection"
            } else {
                "went without a goodbye"
            };
            let text = format!(
                "controller lost: {name} {how}; the run goes on, and stops with its \
                 controlled stop in {} s unless control is claimed",
                protocol::num(inner.session.timeout().as_secs_f64())
            );
            let data = json!({"action": "controller_lost", "by": name});
            macro_rules! lost {
                ($($run:ident),*) => {$(
                    if let Some(s) = &inner.$run {
                        if s.view().state.is_live() {
                            s.shared.add_log_data("note", text.clone(), Some(data.clone()));
                        }
                    }
                )*};
            }
            lost!(sine, random, mixed, mimo_sine, mimo_mixed);
        }
        let now = Instant::now();
        let live = inner.any_live();
        let agent_holds = inner.session.holder_conn() == Some(conn.id) && conn.agent.is_some();
        let changed = if goodbye && agent_holds {
            self.agent_released(&mut inner, conn, now, live)
        } else if goodbye {
            inner.session.release(conn.id, now, live)
        } else {
            inner.session.dropped(conn.id, now)
        };
        if changed {
            self.session_changed(&inner);
        }
    }

    /// The `random.state` object now.
    async fn state_now(&self) -> Value {
        let inner = self.inner.lock().await;
        let v = inner.random.as_ref().map(|r| r.shown(r.view()));
        view::state_json(v.as_deref())
    }

    /// Answer one request from `conn`: the result, and the arrays it references (a
    /// result with arrays travels as a binary frame).
    pub async fn call(
        self: &Arc<Self>,
        conn: &Conn,
        method: &str,
        params: &Map<String, Value>,
    ) -> Result<(Value, Arrays), MethodError> {
        self.call_with(conn, method, params, CallFlags::default())
            .await
    }

    /// [`Service::call`] with the call's flags. An agent connection's call passes
    /// the seat's gate first (`seat_methods`); a person's goes straight through.
    pub async fn call_with(
        self: &Arc<Self>,
        conn: &Conn,
        method: &str,
        params: &Map<String, Value>,
        flags: CallFlags,
    ) -> Result<(Value, Arrays), MethodError> {
        // The agent holding the seat is refused a path into the seat folder
        // `seat_folder` before its level is looked at, so the answer is the same
        // whatever the classified method. The gate's cheap refusals (an agent not
        // holding the seat, a method the table does not class) come first, so the
        // file system is looked at only for the holder; `dispatch` guards every
        // call it carries out the same way.
        if let Some(client) = &conn.agent {
            let holds = self.inner.lock().await.session.holder_conn() == Some(conn.id);
            let checked = holds && crate::seat::classify(method).is_some();
            if let Err(e) = match checked {
                true => self.refuse_seat_paths(method, params).await,
                false => Ok(()),
            } {
                self.agent_refused(client, method, &e).await;
                return Err(e);
            }
        }
        // The seat's verbs, reads, plans, notes and whatever stops or resets a run
        // never wait behind another call (seat_protected::serialized).
        let mut serial = if seat_protected::serialized(method, params) {
            Some(self.seat_serial.lock().await)
        } else {
            None
        };
        if serial.is_some() {
            // While an agent's start waits for the station, nothing that changes
            // what it starts from or drives is taken.
            if let Err(e) = self.no_start_pending(method).await {
                if let Some(client) = &conn.agent {
                    self.agent_refused(client, method, &e).await;
                }
                return Err(e);
            }
        }
        let before = self.marks().await;
        let answer = match &conn.agent {
            Some(client) => {
                self.agent_call(conn, client, method, params, flags, &mut serial)
                    .await
            }
            None => {
                // A start waits for the station without the lock.
                if approval_methods::begins_run(method) {
                    serial.take();
                }
                self.dispatch(conn, method, params).await
            }
        };
        if let Ok((result, _)) = &answer {
            let setup = self.keep_baseline(method, params, result);
            self.after_change(conn, method, params, setup, before).await;
            self.after_seat(conn).await;
        }
        answer
    }

    async fn dispatch(
        self: &Arc<Self>,
        conn: &Conn,
        method: &str,
        params: &Map<String, Value>,
    ) -> Result<(Value, Arrays), MethodError> {
        self.refuse_seat_paths(method, params).await?;
        let _gate = if DRIVE_METHODS.contains(&method) {
            let gate = self.drive_gate.read().await;
            if self.closing.load(Ordering::SeqCst) {
                return Err(shutting_down());
            }
            if instrument_methods::arms_a_run(method) {
                self.instrument_gate()?;
            }
            Some(gate)
        } else {
            None
        };
        match method {
            "random.configure" => {
                MethodError::only_params(params, &["config", "dry_run"])?;
                self.random_configure(conn, params).await
            }
            "random.config" => Ok(self.random_config().await),
            "mimo_random.reference.build_breakpoints"
            | "mimo_random.reference.validate"
            | "mimo_random.reference.import" => self.mimo_reference(method, params).await,
            "shock.configure" => self.shock_configure(conn, params).await,
            "shock.config" => Ok(self.shock_config().await),
            "shock.preview" => self.shock_preview(params).await,
            "shock.pulse" => self.shock_pulse(params).await,
            "srs.configure" => self.srs_configure(conn, params).await,
            "srs.config" => Ok(self.srs_config().await),
            "srs.preview" => self.srs_preview(params).await,
            "srs.pulse" => self.srs_pulse(params).await,
            "mimo_shock.configure" => self.mimo_shock_configure(conn, params).await,
            "mimo_shock.config" => Ok(self.mimo_shock_config().await),
            "mimo_shock.pulse" => self.mimo_shock_pulse(params).await,
            "mimo_sine.configure" => self.mimo_sine_configure(conn, params).await,
            "mimo_twr.configure" => self.mimo_twr_configure(conn, params).await,
            "mimo_sine.config" => Ok(self.mimo_sine_config().await),
            "sine.configure" => {
                MethodError::only_params(params, &["config", "dry_run"])?;
                self.sine_configure(conn, params).await
            }
            "sine.config" => Ok(self.sine_config().await),
            "sine.profile.validate" => {
                MethodError::only_params(params, &["profile", "band_hz", "feasibility"])?;
                self.sine_profile_validate(params).await
            }
            "mixed.configure" => self.mixed_configure(conn, params).await,
            "mixed.config" => Ok(self.mixed_config().await),
            "mimo_mixed.configure" => self.mimo_mixed_configure(conn, params).await,
            "mimo_mixed.config" => Ok(self.mimo_mixed_config().await),
            "mimo_mixed.reference.build_breakpoints"
            | "mimo_mixed.reference.build_rigid_body"
            | "mimo_mixed.reference.validate"
            | "mimo_mixed.reference.import" => self.mimo_mixed_reference(method, params).await,
            "twr.configure" => self.twr_configure(conn, params).await,
            "twr.config" => Ok(self.twr_config().await),
            "twr.reference.import" => self.twr_reference_import(params).await,
            "twr.reference.preview" => self.twr_reference_preview(params).await,
            "twr.record" => self.twr_record(params).await,
            "mimo_twr.record" => self.mimo_twr_record(params).await,
            _ => self
                .call_plain(conn, method, params)
                .await
                .map(|v| (v, Arrays::new())),
        }
    }

    /// The methods whose results carry no arrays.
    async fn call_plain(
        self: &Arc<Self>,
        conn: &Conn,
        method: &str,
        params: &Map<String, Value>,
    ) -> Result<Value, MethodError> {
        match method {
            "sim.profiles" => Ok(json!({
                "profiles": profiles::all().iter().map(|p| p.describe()).collect::<Vec<_>>()
            })),
            "sim.start" => self.sim_start(params).await,
            "sim.stop" => self.sim_stop().await,
            "sim.state" => Ok(self.sim_state().await),

            "session.state" => {
                let inner = self.inner.lock().await;
                let state = self.usable_level(
                    &inner,
                    inner
                        .session
                        .state(conn.id, Instant::now(), inner.any_live()),
                );
                Ok(self.with_agent_seat(state))
            }
            "session.claim" => self.session_claim(conn, params).await,
            "session.release" => {
                let mut inner = self.inner.lock().await;
                let now = Instant::now();
                let live = inner.any_live();
                let held = inner.session.holder_conn() == Some(conn.id);
                let released = if held && conn.agent.is_some() {
                    self.agent_released(&mut inner, conn, now, live)
                } else {
                    inner.session.release(conn.id, now, live)
                };
                if released {
                    self.session_changed(&inner);
                }
                if let Some(s) = inner.shock.as_ref().filter(|_| held) {
                    if s.view().state.is_live() {
                        s.hold(true);
                    }
                }
                if let Some(s) = inner.srs.as_ref().filter(|_| held) {
                    if s.view().state.is_live() {
                        s.hold(true);
                    }
                }
                if let Some(s) = inner.mimo_shock.as_ref().filter(|_| held) {
                    if s.view().state.is_live() {
                        s.hold(true);
                    }
                }
                if let Some(s) = inner.mimo_twr.as_ref().filter(|_| held) {
                    if s.view().state.is_live() {
                        s.hold(true);
                    }
                }
                if let Some(s) = inner.twr.as_ref().filter(|_| held) {
                    if s.view().state.is_live() {
                        s.hold(true);
                    }
                }
                Ok(json!({"role": "observer", "orphan_s": inner.session.orphan_s(now, live)}))
            }

            "seat.hand_off" => self.seat_hand_off(conn, params).await,
            "seat.take_back" => self.seat_take_back(conn, params).await,
            "seat.clients" => self.seat_clients(conn),
            "seat.request" => self.seat_request(conn, params).await,
            "seat.approve" | "seat.decline" | "seat.why" | "seat.setup_ready" => {
                self.seat_decide(conn, method, params).await
            }
            "seat.answer" => self.seat_answer(conn, params).await,
            "run.outcome" => self.run_outcome(conn, params).await,
            "run.note" => self.run_note(conn, params).await,
            "sequence.load" => self.sequence_load(conn, params).await,
            "sequence.validate" => self.sequence_validate(conn, params).await,
            "sequence.start" => self.sequence_start(conn).await,
            "sequence.status" => Ok(self.sequence_status()),
            "sequence.stop" => self.sequence_stop(conn).await,
            "instrument.list" => Ok(self.instrument_list()),
            "instrument.read" => self.instrument_read(params),
            "instrument.action" => self.instrument_action(conn, params).await,

            "station.list" => self.station_list(params).await,
            "station.select" => self.station_select(conn, params).await,
            "channels.get" => {
                let inner = self.inner.lock().await;
                Ok(inner.table.get(&inner.ctx()))
            }
            "channels.set" => self.channels_set(conn, params).await,
            "channels.apply" => self.channels_apply(conn, params).await,

            "random.arm" => {
                MethodError::only_params(params, &["override_ack"])?;
                self.random_arm(conn, params, false).await
            }
            "random.start" => self.random_arm(conn, params, true).await,
            "random.proceed" => self.random_proceed(conn).await,
            "random.level" => {
                MethodError::only_params(params, &["delta_db", "to_db"])?;
                self.random_level(conn, params).await
            }
            "random.mode" => {
                MethodError::only_params(params, &["mode"])?;
                self.random_mode(conn, params).await
            }
            "random.stop" => self.random_end(conn, false).await,
            "random.abort" => self.random_end(conn, true).await,
            "random.reset" => self.random_reset(conn).await,
            "random.clear" => self.random_clear(conn).await,
            "random.state" => Ok(self.state_now().await),
            "random.log" => {
                MethodError::only_params(params, &["since"])?;
                self.random_log(params).await
            }
            "random.subscribe" => {
                MethodError::only_params(params, &["default", "rate_hz", "plots"])?;
                self.random_subscribe(conn, params).await
            }

            "mimo_random.setup" => self.mimo_setup(conn, params).await,
            "mimo_random.validate" => self.mimo_validate(params).await,
            "mimo_random.start" => self.mimo_start(conn).await,
            "mimo_random.proceed" => self.mimo_proceed(conn).await,
            "mimo_random.override" => self.mimo_override(conn, params).await,
            "mimo_random.exclude" => self.mimo_exclude(conn, params).await,
            "mimo_random.iterate_prediction" => self.mimo_iterate(conn, params).await,
            "mimo_random.stop" => self.mimo_end(conn, false).await,
            "mimo_random.abort" => self.mimo_end(conn, true).await,
            "mimo_random.status" => Ok(self.mimo_status_now().await),
            "mimo_random.report" => Ok(self.mimo_report().await),
            "mimo_random.subscribe" => self.mimo_subscribe(conn, params).await,
            "mimo_random.reference.build_rigid_body" => {
                crate::mimo::reference::build_rigid_body(params)
            }
            "mimo_random.identification.save" => {
                self.mimo_identification(conn, params, false).await
            }
            "mimo_random.identification.load" => self.mimo_identification(conn, params, true).await,
            "shock.arm" => self.shock_arm(conn, params, false).await,
            "shock.start" => self.shock_arm(conn, params, true).await,
            "shock.proceed" => self.shock_proceed(conn).await,
            "shock.fire" => self.shock_fire(conn).await,
            "shock.level" => self.shock_level(conn, params).await,
            "shock.train" => self.shock_train(conn, params).await,
            "shock.burst" => self.shock_burst(conn).await,
            "shock.stop" => self.shock_end(conn, false).await,
            "shock.abort" => self.shock_end(conn, true).await,
            "shock.reset" => self.shock_reset(conn).await,
            "shock.clear" => self.shock_clear(conn).await,
            "shock.state" => Ok(self.shock_state_now().await),
            "shock.log" => self.shock_log(params).await,
            "shock.subscribe" => self.shock_subscribe(conn, params).await,
            "shock.pulses" => self.shock_pulses(params).await,
            "srs.target.import" => self.srs_target_import(params).await,
            "srs.table.import" => self.srs_table_import(params).await,
            "srs.arm" => self.srs_arm(conn, params, false).await,
            "srs.start" => self.srs_arm(conn, params, true).await,
            "srs.proceed" => self.srs_proceed(conn).await,
            "srs.fire" => self.srs_fire(conn).await,
            "srs.level" => self.srs_level(conn, params).await,
            "srs.stop" => self.srs_end(conn, false).await,
            "srs.abort" => self.srs_end(conn, true).await,
            "srs.reset" => self.srs_reset(conn).await,
            "srs.clear" => self.srs_clear(conn).await,
            "srs.state" => Ok(self.srs_state_now().await),
            "srs.log" => self.srs_log(params).await,
            "srs.subscribe" => self.srs_subscribe(conn, params).await,
            "srs.pulses" => self.srs_pulses(params).await,
            "mimo_shock.arm" => self.mimo_shock_arm(conn, false).await,
            "mimo_shock.start" => self.mimo_shock_arm(conn, true).await,
            "mimo_shock.proceed" => self.mimo_shock_proceed(conn, params).await,
            "mimo_shock.fire" => self.mimo_shock_fire(conn).await,
            "mimo_shock.stop" => self.mimo_shock_end(conn, false).await,
            "mimo_shock.abort" => self.mimo_shock_end(conn, true).await,
            "mimo_shock.reset" => self.mimo_shock_reset(conn).await,
            "mimo_shock.clear" => self.mimo_shock_clear(conn).await,
            "mimo_shock.state" => Ok(self.mimo_shock_state_now().await),
            "mimo_shock.log" => self.mimo_shock_log(params).await,
            "mimo_shock.subscribe" => self.mimo_shock_subscribe(conn, params).await,
            "mimo_shock.pulses" => self.mimo_shock_pulses(params).await,
            "mimo_sine.arm" => self.mimo_sine_arm(conn, params, false).await,
            "mimo_sine.start" => self.mimo_sine_arm(conn, params, true).await,
            "mimo_sine.proceed" => self.mimo_sine_proceed(conn, params).await,
            "mimo_sine.level" => self.mimo_sine_level(conn, params).await,
            "mimo_sine.mode" => self.mimo_sine_mode(conn, params).await,
            "mimo_sine.hold" => self.mimo_sine_hold(conn, true).await,
            "mimo_sine.resume" => self.mimo_sine_hold(conn, false).await,
            "mimo_sine.reverse" => self.mimo_sine_reverse(conn).await,
            "mimo_sine.jog" => self.mimo_sine_goto(conn, params, true).await,
            "mimo_sine.goto" => self.mimo_sine_goto(conn, params, false).await,
            "mimo_sine.stop" => self.mimo_sine_end(conn, false).await,
            "mimo_sine.abort" => self.mimo_sine_end(conn, true).await,
            "mimo_sine.reset" => self.mimo_sine_reset(conn).await,
            "mimo_sine.clear" => self.mimo_sine_clear(conn).await,
            "mimo_sine.state" => Ok(self.mimo_sine_state_now().await),
            "mimo_sine.log" => self.mimo_sine_log(params).await,
            "mimo_sine.report" => Ok(self.mimo_sine_report().await),
            "mimo_sine.subscribe" => self.mimo_sine_subscribe(conn, params).await,
            "mimo_twr.config" => Ok(self.mimo_twr_config().await),
            "mimo_twr.reference.import" => self.mimo_twr_reference_import(params).await,
            "mimo_twr.subscribe" => self.mimo_twr_subscribe(conn, params).await,
            "mimo_twr.arm" => self.mimo_twr_arm(conn, false).await,
            "mimo_twr.start" => self.mimo_twr_arm(conn, true).await,
            "mimo_twr.resolve_hold" => self.mimo_twr_resolve_hold(conn, params).await,
            "mimo_twr.proceed" => self.mimo_twr_proceed(conn).await,
            "mimo_twr.iterate" => self.mimo_twr_play(conn, false).await,
            "mimo_twr.play" => self.mimo_twr_play(conn, true).await,
            "mimo_twr.level" => self.mimo_twr_level(conn, params).await,
            "mimo_twr.stop" => self.mimo_twr_end(conn, false).await,
            "mimo_twr.abort" => self.mimo_twr_end(conn, true).await,
            "mimo_twr.reset" => self.mimo_twr_reset(conn).await,
            "mimo_twr.clear" => self.mimo_twr_clear(conn).await,
            "mimo_twr.state" => Ok(self.mimo_twr_state_now().await),
            "mimo_twr.log" => self.mimo_twr_log(params).await,
            "mimo_twr.plays" => self.mimo_twr_plays(params).await,
            "mimo_twr.report" => Ok(self.mimo_twr_report().await),
            "sine.profile.import" => {
                MethodError::only_params(params, &["path", "text"])?;
                self.sine_profile_import(params).await
            }
            "sine.arm" => {
                MethodError::only_params(params, &["override_ack"])?;
                self.sine_arm(conn, params, false).await
            }
            "sine.start" => self.sine_arm(conn, params, true).await,
            "sine.proceed" => self.sine_proceed(conn).await,
            "sine.level" => {
                MethodError::only_params(params, &["delta_db", "to_db"])?;
                self.sine_level(conn, params).await
            }
            "sine.mode" => {
                MethodError::only_params(params, &["mode"])?;
                self.sine_mode(conn, params).await
            }
            "sine.hold" => self.sine_hold(conn, true).await,
            "sine.resume" => self.sine_hold(conn, false).await,
            "sine.reverse" => self.sine_reverse(conn).await,
            "sine.jog" => {
                MethodError::only_params(params, &["delta_hz"])?;
                self.sine_jog(conn, params).await
            }
            "sine.goto" => {
                MethodError::only_params(params, &["hz"])?;
                self.sine_goto(conn, params).await
            }
            "sine.adjust" => {
                MethodError::only_params(params, &["key", "value"])?;
                self.sine_adjust(conn, params).await
            }
            "sine.stop" => self.sine_end(conn, false).await,
            "sine.abort" => self.sine_end(conn, true).await,
            "sine.reset" => self.sine_reset(conn).await,
            "sine.clear" => self.sine_clear(conn).await,
            "sine.state" => Ok(self.sine_state_now().await),
            "sine.log" => self.sine_log(params).await,
            "sine.subscribe" => {
                MethodError::only_params(params, &["default", "rate_hz", "plots"])?;
                self.sine_subscribe(conn, params).await
            }
            "mixed.arm" => self.mixed_arm(conn, params, false).await,
            "mixed.start" => self.mixed_arm(conn, params, true).await,
            "mixed.proceed" | "mixed.level" | "mixed.mode" | "mixed.hold" | "mixed.resume"
            | "mixed.part" | "mixed.adjust" => self.mixed_running_verb(conn, method, params).await,
            "mixed.stop" => Ok(self.mixed_end(conn, false).await),
            "mixed.abort" => Ok(self.mixed_end(conn, true).await),
            "mixed.reset" => self.mixed_reset(conn).await,
            "mixed.clear" => self.mixed_clear(conn).await,
            "mixed.state" => Ok(self.mixed_state_now().await),
            "mixed.log" => self.mixed_log(params).await,
            "mixed.subscribe" => self.mixed_subscribe(conn, params).await,
            "mimo_mixed.arm" => self.mimo_mixed_arm(conn, false).await,
            "mimo_mixed.start" => self.mimo_mixed_arm(conn, true).await,
            "mimo_mixed.proceed"
            | "mimo_mixed.override"
            | "mimo_mixed.level"
            | "mimo_mixed.mode"
            | "mimo_mixed.hold"
            | "mimo_mixed.resume"
            | "mimo_mixed.part" => self.mimo_mixed_running_verb(conn, method, params).await,
            "mimo_mixed.stop" => Ok(self.mimo_mixed_end(conn, false).await),
            "mimo_mixed.abort" => Ok(self.mimo_mixed_end(conn, true).await),
            "mimo_mixed.reset" => self.mimo_mixed_reset(conn).await,
            "mimo_mixed.clear" => self.mimo_mixed_clear(conn).await,
            "mimo_mixed.state" => Ok(self.mimo_mixed_state_now().await),
            "mimo_mixed.log" => self.mimo_mixed_log(params).await,
            "mimo_mixed.subscribe" => self.mimo_mixed_subscribe(conn, params).await,
            m if crate::mimo_mixed::not_built(m).is_some() => {
                Err(crate::mimo_mixed::not_built(m).expect("listed"))
            }
            "twr.arm" => self.twr_arm(conn, params, false).await,
            "twr.start" => self.twr_arm(conn, params, true).await,
            "twr.proceed" => self.twr_proceed(conn).await,
            "twr.iterate" => self.twr_iterate(conn).await,
            "twr.play" => self.twr_play(conn).await,
            "twr.level" => self.twr_level(conn, params).await,
            "twr.freeze" => self.twr_freeze(conn, params).await,
            "explorer.configure" => self.explorer_configure(conn, params).await,
            "explorer.config" => Ok(self.explorer_config().await),
            "explorer.start" => self.explorer_start(conn).await,
            "explorer.steer" => self.explorer_steer(conn, params).await,
            "explorer.sweep" => self.explorer_sweep(conn, params).await,
            "explorer.hold" => self.explorer_hold(conn).await,
            "explorer.stop" => self.explorer_end(conn, false).await,
            "explorer.abort" => self.explorer_end(conn, true).await,
            "explorer.survey" => self.explorer_survey(params).await,
            "explorer.survey.clear" => self.explorer_survey_clear(conn).await,
            "explorer.reset" => self.explorer_reset(conn).await,
            "explorer.clear" => self.explorer_clear(conn).await,
            "explorer.state" => Ok(self.explorer_state_now().await),
            "explorer.log" => self.explorer_log(params).await,
            "explorer.subscribe" => self.explorer_subscribe(conn, params).await,
            "playback.configure" => self.playback_configure(conn, params).await,
            "playback.config" => Ok(self.playback_config().await),
            "playback.start" => self.playback_start(conn).await,
            "playback.stop" => self.playback_end(conn, false).await,
            "playback.abort" => self.playback_end(conn, true).await,
            "playback.reset" => self.playback_reset(conn).await,
            "playback.clear" => self.playback_clear(conn).await,
            "playback.state" => Ok(self.playback_state_now().await),
            "playback.log" => self.playback_log(params).await,
            "modal_test.configure" => self.modal_test_configure(conn, params).await,
            "modal_test.config" => Ok(self.modal_test_config().await),
            "modal_test.start" => self.modal_test_start(conn).await,
            "modal_test.select" => self.modal_test_call(conn, "select", params).await,
            "modal_test.next" => self.modal_test_call(conn, "next", params).await,
            "modal_test.previous" => self.modal_test_call(conn, "previous", params).await,
            "modal_test.arm" => self.modal_test_call(conn, "arm", params).await,
            "modal_test.disarm" => self.modal_test_call(conn, "disarm", params).await,
            "modal_test.accept" => self.modal_test_call(conn, "accept", params).await,
            "modal_test.reject" => self.modal_test_call(conn, "reject", params).await,
            "modal_test.undo" => self.modal_test_call(conn, "undo", params).await,
            "modal_test.clear_point" => self.modal_test_call(conn, "clear_point", params).await,
            "modal_test.target_from_hit" => {
                self.modal_test_call(conn, "target_from_hit", params).await
            }
            "modal_test.drive_start" => self.modal_test_call(conn, "drive_start", params).await,
            "modal_test.drive_stop" => self.modal_test_call(conn, "drive_stop", &Map::new()).await,
            "modal_test.sim_hit" => self.modal_test_call(conn, "sim_hit", params).await,
            "modal_test.end" => self.modal_test_end(conn, false).await,
            "modal_test.abort" => self.modal_test_end(conn, true).await,
            "modal_test.reset" => self.modal_test_reset(conn).await,
            "modal_test.clear" => self.modal_test_clear(conn).await,
            "modal_test.state" => Ok(self.modal_test_state_now().await),
            "modal_test.log" => self.modal_test_log(params).await,
            "recorder.configure" => self.recorder_configure(conn, params).await,
            "recorder.config" => Ok(self.recorder_config().await),
            "recorder.start" => self.recorder_start(conn, params).await,
            "recorder.arm" => self.recorder_arm(conn, params).await,
            "recorder.disarm" => self.recorder_disarm(conn, params).await,
            "recorder.record" => self.recorder_record(conn, params).await,
            "recorder.cut" => self.recorder_cut(conn, params).await,
            "recorder.stop" => self.recorder_end(conn, false).await,
            "recorder.abort" => self.recorder_end(conn, true).await,
            "recorder.recordings" => self.recorder_recordings(params).await,
            "recorder.marks" => self.recorder_marks(params).await,
            "recorder.reset" => self.recorder_reset(conn).await,
            "recorder.clear" => self.recorder_clear(conn).await,
            "recorder.state" => Ok(self.recorder_state_now().await),
            "recorder.log" => self.recorder_log(params).await,
            "recorder.subscribe" => self.recorder_subscribe(conn, params).await,
            "twr.stop" => self.twr_end(conn, false).await,
            "twr.abort" => self.twr_end(conn, true).await,
            "twr.reset" => self.twr_reset(conn).await,
            "twr.clear" => self.twr_clear(conn).await,
            "twr.state" => Ok(self.twr_state_now().await),
            "twr.log" => self.twr_log(params).await,
            "twr.subscribe" => self.twr_subscribe(conn, params).await,
            "twr.plays" => self.twr_plays(params).await,
            "laws.list" => self.laws_list(params).await,
            "laws.import" => self.laws_import(conn, params).await,
            "laws.check" if params.get("mimo_mixed").is_some_and(|m| !m.is_null()) => {
                self.mimo_mixed_laws_check(conn, params).await
            }
            "laws.check" if params.get("mixed").is_some_and(|m| !m.is_null()) => {
                self.mixed_laws_check(conn, params).await
            }
            // Before the MIMO Sine and MIMO Shock arms: built-in names are
            // shared across worlds, and this arm takes a built-in only when
            // `"world": "twr_mimo"` names it.
            "laws.check" if self.mimo_twr_law_id(conn, params).await.is_some() => {
                let id = self.mimo_twr_law_id(conn, params).await.unwrap_or_default();
                let mut p = params.clone();
                p.remove("path");
                p.insert("id".into(), Value::from(id));
                self.mimo_twr_laws_check(conn, &p).await
            }
            "laws.check" if self.mimo_sine_law_id(conn, params).await.is_some() => {
                let id = self
                    .mimo_sine_law_id(conn, params)
                    .await
                    .unwrap_or_default();
                let mut p = params.clone();
                p.remove("path");
                p.insert("id".into(), Value::from(id));
                self.mimo_sine_laws_check(conn, &p).await
            }
            "laws.check" if self.mimo_shock_law_id(conn, params).await.is_some() => {
                let id = self
                    .mimo_shock_law_id(conn, params)
                    .await
                    .unwrap_or_default();
                let mut p = params.clone();
                p.remove("path");
                p.insert("id".into(), Value::from(id));
                self.mimo_shock_laws_check(conn, &p).await
            }
            "laws.check" => match self.classical_law_id(conn, params).await {
                Some(id) => {
                    let mut p = params.clone();
                    p.remove("path");
                    p.insert("id".into(), Value::from(id));
                    self.shock_laws_check(conn, &p).await
                }
                None => match self.srs_law_id(conn, params).await {
                    Some(id) => {
                        let mut p = params.clone();
                        p.remove("path");
                        p.insert("id".into(), Value::from(id));
                        self.srs_laws_check(conn, &p).await
                    }
                    None => match self.sine_law_id(conn, params).await {
                        Some(id) => {
                            let mut p = params.clone();
                            p.remove("path");
                            p.insert("id".into(), Value::from(id));
                            self.sine_laws_check(conn, &p).await
                        }
                        None => match self.twr_law_id(conn, params).await {
                            Some(id) => {
                                let mut p = params.clone();
                                p.remove("path");
                                p.insert("id".into(), Value::from(id));
                                self.twr_laws_check(conn, &p).await
                            }
                            None => self.laws_check(conn, params).await,
                        },
                    },
                },
            },
            other => Err(MethodError::new(
                ErrorCode::UnknownMethod,
                format!("the control service has no method \"{other}\"; it serves {METHODS}"),
            )),
        }
    }

    // ---- session ------------------------------------------------------------------

    async fn session_claim(
        &self,
        conn: &Conn,
        params: &Map<String, Value>,
    ) -> Result<Value, MethodError> {
        let name = protocol::named_str(params, "name")?;
        if name.is_some_and(str::is_empty) {
            return Err(MethodError::bad_params(
                "name",
                "\"name\" must not be empty",
            ));
        }
        let lease = protocol::named_str(params, "lease")?;
        let mut inner = self.inner.lock().await;
        let taken_from = match &conn.agent {
            Some(_) => None,
            None => inner.session.agent_seat().map(|a| a.client.name.clone()),
        };
        let c = match &conn.agent {
            Some(client) => inner
                .session
                .claim_agent(conn.id, client, lease, Instant::now())?,
            None => inner
                .session
                .claim(conn.id, name, lease, &conn.peer, Instant::now())?,
        };
        if let Some(agent) = taken_from {
            self.taken_back(&inner, conn, &agent);
        }
        let who = inner.session.client_name(conn.id, &conn.peer);
        self.control_back(&inner, &who, c.resumed);
        self.session_changed(&inner);
        Ok(json!({
            "role": "controller", "lease": c.lease, "resumed": c.resumed,
            "heartbeat_s": inner.session.heartbeat().as_secs_f64(),
            "timeout_s": inner.session.timeout().as_secs_f64(),
        }))
    }

    /// Control is held again, by `who` (a claim, a take-back, or the seat returned
    /// to the person who handed it off): runs held when their controller left
    /// resume, and the logs say who holds control. With `resumed` (control was
    /// lost, not handed over), MIMO Random and the continuous modules are told the
    /// controller is back, so the controlled stop their logs announced is off.
    fn control_back(&self, inner: &Inner, who: &str, resumed: bool) {
        if resumed {
            if let Some(m) = &inner.mimo {
                m.controller_back(who);
            }
            let data = json!({"action": "controller_back", "by": who});
            macro_rules! back {
                ($($run:ident),*) => {$(
                    if let Some(s) = &inner.$run {
                        if s.view().state.is_live() {
                            s.shared.add_log_data(
                                "note",
                                format!("controller back: {who}"),
                                Some(data.clone()),
                            );
                        }
                    }
                )*};
            }
            back!(sine, random, mixed, mimo_sine, mimo_mixed);
        }
        if let Some(s) = &inner.shock {
            if s.shared.signals.held() {
                s.hold(false);
                s.shared.add_log_data(
                    "note",
                    format!("{who} holds control; firing resumes"),
                    Some(json!({"action": "resume", "by": who})),
                );
            }
        }
        if let Some(s) = &inner.srs {
            if s.shared.signals.held() {
                s.hold(false);
                s.shared.add_log_data(
                    "note",
                    format!("{who} holds control; firing resumes"),
                    Some(json!({"action": "resume", "by": who})),
                );
            }
        }
        if let Some(s) = &inner.mimo_shock {
            if s.shared.signals.held() {
                s.hold(false);
                s.shared
                    .add_log("note", format!("{who} holds control; firing resumes"));
            }
        }
        if let Some(s) = &inner.mimo_twr {
            if s.shared.signals.held() {
                s.hold(false);
                s.shared
                    .add_log("note", format!("{who} holds control; the plays resume"));
            }
        }
        if let Some(s) = &inner.twr {
            if s.shared.signals.held() {
                s.hold(false);
                s.shared.add_log_data(
                    "note",
                    format!("{who} holds control; plays resume"),
                    Some(json!({"action": "resume", "by": who})),
                );
            }
        }
    }

    // ---- stations and the table ---------------------------------------------------

    async fn scan(&self) -> station::Scan {
        let scanner = self.opts.scanner.clone();
        tokio::task::spawn_blocking(move || station::take_scan(&*scanner))
            .await
            .unwrap_or_else(|e| station::Scan {
                at_unix: unix_s(),
                result: Err(station::ScanFailure {
                    reason: "scan_failed",
                    message: format!("The scan did not complete: {e}"),
                }),
            })
    }

    async fn station_list(&self, params: &Map<String, Value>) -> Result<Value, MethodError> {
        let rescan = protocol::param_bool(params, "rescan")?.unwrap_or(false);
        let never = self.inner.lock().await.stations.last_scan().is_none();
        if rescan || never {
            let scan = self.scan().await;
            let mut inner = self.inner.lock().await;
            inner.stations.record_scan(scan);
            self.station_changed(&inner);
            return Ok(inner.stations.list());
        }
        Ok(self.inner.lock().await.stations.list())
    }

    async fn station_select(
        &self,
        conn: &Conn,
        params: &Map<String, Value>,
    ) -> Result<Value, MethodError> {
        {
            let inner = self.inner.lock().await;
            inner.session.require_controller(conn.id)?;
            inner.run_active()?;
        }
        match protocol::named_str(params, "kind")? {
            Some("sim") => {
                let models = station::SimModels::from_params(params.get("simulator"))?;
                let mut inner = self.inner.lock().await;
                inner.session.require_controller(conn.id)?;
                inner.run_active()?;
                inner.stations.select_sim(models);
                self.station_changed(&inner);
                Ok(json!({"selected": inner.stations.selected_json()}))
            }
            Some("ni") => {
                if !matches!(params.get("simulator"), None | Some(Value::Null)) {
                    return Err(MethodError::bad_params(
                        "simulator",
                        "The simulator's models are set with the simulator, not with NI.",
                    ));
                }
                let devices: Vec<String> = match params.get("devices") {
                    Some(Value::Array(a))
                        if !a.is_empty()
                            && a.iter().all(|d| d.as_str().is_some_and(|s| !s.is_empty())) =>
                    {
                        a.iter()
                            .filter_map(|d| d.as_str().map(str::to_owned))
                            .collect()
                    }
                    _ => {
                        return Err(MethodError::bad_params(
                            "devices",
                            "Selecting NI hardware needs at least one device.",
                        ))
                    }
                };
                let scan = self.scan().await;
                let busy = station::hardware_holder(&self.opts.data_root);
                let mut inner = self.inner.lock().await;
                inner.session.require_controller(conn.id)?;
                inner.run_active()?;
                let r = inner.stations.select_ni(devices, scan, busy);
                // The scan changed whether or not the selection was accepted.
                self.station_changed(&inner);
                r?;
                Ok(json!({"selected": inner.stations.selected_json()}))
            }
            other => Err(MethodError::bad_params(
                "kind",
                format!(
                    "\"kind\" is \"sim\" or \"ni\", not {}",
                    other.map_or("absent".to_owned(), |k| format!("\"{k}\""))
                ),
            )),
        }
    }

    async fn channels_set(
        &self,
        conn: &Conn,
        params: &Map<String, Value>,
    ) -> Result<Value, MethodError> {
        let revision = params
            .get("revision")
            .and_then(Value::as_u64)
            .ok_or_else(|| {
                MethodError::bad_params(
                    "revision",
                    "A table edit names the revision it was made from.",
                )
            })?;
        let channels = params
            .get("channels")
            .ok_or_else(|| MethodError::bad_params("channels", "A table edit carries its rows."))?;
        let table = table::parse_rows(channels)?;
        let source = table::parse_source(params)?;
        let dry_run = protocol::param_bool(params, "dry_run")?.unwrap_or(false);
        let mut inner = self.inner.lock().await;
        let report = table::validate(&table, &inner.ctx());
        if dry_run {
            return Ok(json!({"revision": inner.table.revision, "report": report.to_json()}));
        }
        inner.session.require_controller(conn.id)?;
        inner.run_active()?;
        if revision != inner.table.revision {
            let current = inner.table.revision;
            return Err(MethodError::named(
                ErrorCode::Refused,
                "stale_revision",
                format!(
                    "The table changed since revision {revision} (it is now {current}); read it \
                     again and review the change before sending."
                ),
            )
            .with_detail(json!({"current": current, "provided": revision})));
        }
        if !report.errors.is_empty() {
            return Err(table_invalid(&report, "so it was not written"));
        }
        let now = unix_ms() as f64 / 1000.0;
        inner.table.table = table;
        inner.table.revision += 1;
        // A table from a project or a file is restored until the operator applies
        // it; one typed or edited in this session is applied as it is set.
        inner.table.restored = source.map(|(kind, name)| table::Restored {
            source: kind,
            name,
            at_unix: now,
        });
        inner.table.keep(now);
        self.emit("channels.changed", inner.table.get(&inner.ctx()));
        Ok(json!({"revision": inner.table.revision, "report": report.to_json()}))
    }

    /// `channels.apply`: the operator applies the restored table they were shown.
    async fn channels_apply(
        &self,
        conn: &Conn,
        params: &Map<String, Value>,
    ) -> Result<Value, MethodError> {
        let revision = params
            .get("revision")
            .and_then(Value::as_u64)
            .ok_or_else(|| {
                MethodError::bad_params(
                    "revision",
                    "Applying a table names the revision the operator was shown.",
                )
            })?;
        let mut inner = self.inner.lock().await;
        inner.session.require_controller(conn.id)?;
        inner.run_active()?;
        let report = table::validate(&inner.table.table, &inner.ctx());
        if !report.errors.is_empty() {
            return Err(table_invalid(&report, "so it cannot be applied"));
        }
        let was = inner.table.apply(revision)?;
        eprintln!(
            "sds-control: {} applied the channel table (revision {}, {} rows) restored from {} \
             at {}",
            conn.peer,
            inner.table.revision,
            inner.table.table.channels.len(),
            was.words(),
            table::utc_words(was.at_unix)
        );
        self.emit("channels.changed", inner.table.get(&inner.ctx()));
        Ok(
            json!({"revision": inner.table.revision, "applied": was.to_json(),
                  "report": report.to_json()}),
        )
    }

    // ---- Random -------------------------------------------------------------------

    async fn random_configure(
        &self,
        conn: &Conn,
        params: &Map<String, Value>,
    ) -> Result<(Value, Arrays), MethodError> {
        let config = params
            .get("config")
            .filter(|c| c.is_object())
            .ok_or_else(|| {
                MethodError::bad_params("config", "Configuring needs a test configuration.")
            })?;
        let cfg = rconfig::parse(config)?;
        let dry_run = protocol::param_bool(params, "dry_run")?.unwrap_or(false);
        let mut inner = self.inner.lock().await;
        let table_report = table::validate(&inner.table.table, &inner.ctx());
        let (report, derived) = cfg.check(&inner.table.table);
        if dry_run {
            let mut all = table_report.clone();
            all.extend(report.clone());
            let derived = if all.errors.is_empty() { derived } else { None };
            let mut arrays = Arrays::new();
            let views = match &derived {
                Some(_) => vec![view::reference_view(
                    &view::lines_on(&cfg.loop_config(), &cfg),
                    &mut arrays,
                )],
                None => Vec::new(),
            };
            return Ok((
                json!({
                    "errors": all.errors.iter().map(|i| i.to_json()).collect::<Vec<_>>(),
                    "warnings": all.warnings.iter().map(|i| i.to_json()).collect::<Vec<_>>(),
                    "derived": derived.map_or(Value::Null, |d| d.to_json()),
                    "views": views,
                }),
                arrays,
            ));
        }
        inner.session.require_controller(conn.id)?;
        inner.run_active()?;
        if !table_report.errors.is_empty() {
            return Err(table_invalid(&table_report, "on this station"));
        }
        let Some(derived) = derived else {
            return Err(rrun::config_invalid(&report));
        };
        let run = self.new_run(&mut inner, cfg, &derived)?;
        let v = run.view();
        Ok((
            json!({
                "state": view::state_json(Some(&v)),
                "derived": derived.to_json(),
                "warnings": report.warnings.iter().map(|i| i.to_json()).collect::<Vec<_>>(),
            }),
            Arrays::new(),
        ))
    }

    /// `random.config`: what the present run was configured with.
    async fn random_config(&self) -> (Value, Arrays) {
        let inner = self.inner.lock().await;
        let mut arrays = Arrays::new();
        let result = match &inner.random {
            None => json!({"run_id": null, "config": null, "derived": null, "views": []}),
            Some(run) => json!({
                "run_id": run.id,
                "config": run.config,
                "derived": run.derived,
                "views": [view::reference_view(&run.reference, &mut arrays)],
            }),
        };
        (result, arrays)
    }

    /// Create a run (replacing the one before) and start its thread.
    fn new_run(
        &self,
        inner: &mut Inner,
        cfg: rconfig::WireConfig,
        derived: &rconfig::Derived,
    ) -> Result<Arc<RandomRun>, MethodError> {
        inner.runs += 1;
        let run_id = format!("r-{:04}", inner.runs);
        let class = inner.stations.class();
        let selected = inner.stations.selected().clone();
        let devices: Vec<(String, String)> = match &selected {
            Selection::Sim => Vec::new(),
            Selection::Ni { devices } => devices
                .iter()
                .map(|id| {
                    let sn = inner
                        .stations
                        .devices()
                        .iter()
                        .find(|d| &d.id == id)
                        .map(|d| d.serial.clone())
                        .unwrap_or_default();
                    (id.clone(), sn)
                })
                .collect(),
        };
        let station_ref = StationRef {
            kind: if selected == Selection::Sim {
                "sim"
            } else {
                "ni"
            },
            class: station::class_name(class),
            devices,
        };
        let initial = RunView {
            run_id: run_id.clone(),
            title: cfg.title.clone(),
            state: State::Configured,
            phase: "idle",
            mode: cfg.mode,
            levels_db: cfg.levels.iter().map(|l| l.0).collect(),
            full_level_s: cfg.full_level_s,
            station: station_ref.clone(),
            grid: derived.grid.clone(),
            clock: None,
            level_db: None,
            live_level_db: None,
            drive_now_db: None,
            drive_level_db: None,
            elapsed_s: None,
            at_level_s: None,
            remaining_at_level_s: None,
            alarm: false,
            feasibility: None,
            checks: None,
            end: None,
            loops: 0,
            control_rms_g: None,
            reference_rms_g: None,
            drive_rms_v: None,
            lines_alarm: 0,
            lines_abort: 0,
            channels: rrun::live_channels(&inner.table.table),
            alarms: Vec::new(),
            lines: None,
            control_psd: None,
            drive_psd: None,
            inputs: None,
            coherence: None,
            limits: Arc::new(Vec::new()),
            level_s: None,
            streaming: false,
            record: None,
        };
        let shared = Arc::new(RunShared::new(initial.clone(), self.notify.clone()));
        let raw = cfg.raw.clone();
        let reference = Arc::new(view::lines_on(&cfg.loop_config(), &cfg));
        let title = cfg.title.clone();
        let plan = RunPlan {
            run_id: run_id.clone(),
            config: cfg,
            sim_speed: self.opts.sim_speed,
            capture_root: Some(self.opts.records_root()),
            timeout_s: self.opts.timeout.as_secs_f64(),
            record: self.opts.record.clone(),
        };
        let (tx, rx) = std::sync::mpsc::channel();
        rrun::spawn(plan, initial.clone(), shared.clone(), rx)
            .map_err(|e| MethodError::internal(format!("could not start the run thread: {e}")))?;
        let run = Arc::new(RandomRun::new(
            run_id,
            shared.clone(),
            tx,
            raw,
            derived.to_json(),
            reference,
        ));
        inner.random = Some(run.clone());
        // The log starts at configure.
        shared.add_log(
            "state",
            format!("configured \"{title}\" on {}", initial.station.class),
        );
        let _ = self.notify.send((run.id.clone(), Arc::new(initial)));
        Ok(run)
    }

    /// What a run arms on now: the current table and the selected station.
    fn arm_context(
        &self,
        inner: &Inner,
        run: &RandomRun,
        conn: &Conn,
    ) -> Result<ArmContext, MethodError> {
        inner.table.arm_gate()?;
        let report = table::validate(&inner.table.table, &inner.ctx());
        if !report.errors.is_empty() {
            return Err(table_invalid(
                &report,
                "on this station, so the run cannot arm",
            ));
        }
        let fs_hz = run.view().grid.fs_hz;
        let plan = match inner.stations.selected() {
            Selection::Sim => StationPlan::sim(fs_hz),
            Selection::Ni { devices } => {
                let (inputs, outputs) = hertzforge_station::physical_from_table(&inner.table.table);
                StationPlan::Ni {
                    devices: devices.clone(),
                    inputs,
                    outputs,
                    fs_hz,
                }
            }
        };
        Ok(ArmContext {
            table: inner.table.table.clone(),
            station: plan,
            scanner: self.opts.scanner.clone(),
            data_root: self.opts.data_root.clone(),
            bind: self.opts.bind.clone(),
            revision: inner.table.revision,
            devices: inner.stations.devices().to_vec(),
            by: inner.session.client_name(conn.id, &conn.peer),
        })
    }

    async fn random_arm(
        self: &Arc<Self>,
        conn: &Conn,
        params: &Map<String, Value>,
        start: bool,
    ) -> Result<Value, MethodError> {
        let ack =
            if start {
                None
            } else {
                match params.get("override_ack") {
                    None | Some(Value::Null) => None,
                    Some(Value::String(s)) if !s.trim().is_empty() => Some(s.clone()),
                    Some(_) => return Err(MethodError::bad_params(
                        "override_ack",
                        "An override acknowledgement is the operator's own words; it cannot be \
                         empty.",
                    )),
                }
            };
        let (run, ctx) = {
            let inner = self.inner.lock().await;
            inner.session.require_controller(conn.id)?;
            let run = inner.need_run()?;
            let v = run.view();
            if v.state == State::Finished {
                return Err(MethodError::named(
                    ErrorCode::Refused,
                    "run_finished",
                    "This run has finished; reset or configure again to run.",
                )
                .with_detail(json!({"outcome": v.end.as_ref().map(|e| e.outcome)})));
            }
            if v.state.is_busy() || (!start && v.state == State::Armed) {
                inner.run_active()?;
            }
            if inner.mimo_live()
                || inner.shock_live()
                || inner.srs_live()
                || inner.sine_live()
                || inner.mixed_live()
                || inner.mimo_mixed_live()
                || inner.twr_live()
                || inner.explorer_live()
                || inner.recorder_live()
                || inner.playback_live()
                || inner.modal_test_live()
                || inner.mimo_shock_live()
                || inner.mimo_sine_live()
                || inner.mimo_twr_live()
            {
                inner.run_active()?;
            }
            if inner.sim_running() {
                let id = inner.sim.run.as_ref().map(|r| r.run_id().to_owned());
                return Err(MethodError::named(
                    ErrorCode::Refused,
                    "run_active",
                    format!(
                        "Simulation {} is running; stop it first.",
                        id.as_deref().unwrap_or("")
                    ),
                )
                .with_detail(json!({ "run_id": id })));
            }
            let ctx = self.arm_context(&inner, &run, conn)?;
            (run, ctx)
        };
        if start {
            run.ask(|reply| Cmd::Start { ctx, reply }, ARM_WAIT).await?;
            self.spawn_live(run.clone());
        } else {
            let ack = match ack {
                Some(words) => Some(Signed {
                    words,
                    by: self.sender(conn).await,
                }),
                None => None,
            };
            run.ask(|reply| Cmd::Arm { ack, ctx, reply }, ARM_WAIT)
                .await?;
        }
        Ok(view::state_json(Some(&run.view())))
    }

    /// Publish `run`'s live data until it has finished, then once more with the
    /// final state: `random.live` five times a second for the connections on the
    /// default subscription, and `random.data` at each subscribed connection's own
    /// rate (schema/PROTOCOL.md, "Live Display" and "Live Data Subscriptions").
    fn spawn_live(self: &Arc<Self>, run: Arc<RandomRun>) {
        let svc = self.clone();
        tokio::spawn(async move {
            let mut tick = tokio::time::interval(LIVE_TICK);
            tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
            let mut last_live: Option<Instant> = None;
            loop {
                tick.tick().await;
                let current = svc
                    .inner
                    .lock()
                    .await
                    .random
                    .as_ref()
                    .is_some_and(|r| r.id == run.id);
                let v = run.view();
                if !v.streaming {
                    if !current {
                        break;
                    }
                    continue;
                }
                let v = run.live_view(v);
                let last = v.state == State::Finished || !current;
                let now = Instant::now();
                if last || last_live.is_none_or(|t| now >= t + DISPLAY_PERIOD - DATA_SLACK) {
                    last_live = Some(now);
                    let mut arrays = Arrays::new();
                    let data = view::live_json(&v, &mut arrays);
                    svc.emit_live(data, &arrays);
                }
                let due: Vec<(ConnId, Arc<Subscription>)> = {
                    let mut displays = svc.displays();
                    displays
                        .iter_mut()
                        .filter(|(_, d)| {
                            last || d
                                .last
                                .is_none_or(|t| now + DATA_SLACK >= t + d.sub.period())
                        })
                        .map(|(id, d)| {
                            d.last = Some(now);
                            (*id, d.sub.clone())
                        })
                        .collect()
                };
                for (conn, sub) in due {
                    svc.emit_data(conn, &v, &sub);
                }
                if last {
                    break;
                }
            }
        });
    }

    async fn controlled_run(&self, conn: &Conn) -> Result<Arc<RandomRun>, MethodError> {
        let inner = self.inner.lock().await;
        inner.session.require_controller(conn.id)?;
        inner.need_run()
    }

    /// How the run log names the client on `conn` as the sender of a command: the
    /// seat holder by the name it claimed with, anyone else by its address.
    pub(crate) async fn sender(&self, conn: &Conn) -> String {
        let inner = self.inner.lock().await;
        inner.session.client_name(conn.id, &conn.peer)
    }

    async fn random_proceed(&self, conn: &Conn) -> Result<Value, MethodError> {
        let run = self.controlled_run(conn).await?;
        let v = run.view();
        if v.state != State::Review {
            return Err(wrong_state(&v, "Proceeding"));
        }
        let by = self.sender(conn).await;
        run.ask(|reply| Cmd::Proceed { by, reply }, wait_for(&run))
            .await?;
        Ok(view::state_json(Some(&run.view())))
    }

    async fn random_level(
        &self,
        conn: &Conn,
        params: &Map<String, Value>,
    ) -> Result<Value, MethodError> {
        let delta = protocol::named_f64(params, "delta_db")?;
        let to = protocol::named_f64(params, "to_db")?;
        let target = match (delta, to) {
            (Some(d), None) => LevelTarget::Delta(d),
            (None, Some(t)) => LevelTarget::To(t),
            _ => {
                return Err(MethodError::bad_params(
                    "delta_db",
                    "A level change gives either a step in dB or a level of the schedule.",
                ))
            }
        };
        let run = self.controlled_run(conn).await?;
        let v = run.view();
        if v.mode != RunMode::Manual {
            return Err(MethodError::named(
                ErrorCode::Refused,
                "manual_mode_required",
                "Level changes need the manual ladder; switch the ladder to manual first.",
            )
            .with_detail(json!({"mode": view::mode_name(v.mode)})));
        }
        if !(v.state == State::Running && matches!(v.phase, "engaged" | "full_level")) {
            return Err(wrong_state(&v, "A level change"));
        }
        let by = self.sender(conn).await;
        let level = run
            .ask(|reply| Cmd::Level { target, by, reply }, wait_for(&run))
            .await?;
        Ok(json!({"level_db": protocol::num(rconfig::round(level, 2))}))
    }

    async fn random_mode(
        &self,
        conn: &Conn,
        params: &Map<String, Value>,
    ) -> Result<Value, MethodError> {
        let mode = match protocol::named_str(params, "mode")? {
            Some("auto") => RunMode::Auto,
            Some("manual") => RunMode::Manual,
            _ => {
                return Err(MethodError::bad_params(
                    "mode",
                    "\"mode\" is \"auto\" or \"manual\".",
                ))
            }
        };
        let run = self.controlled_run(conn).await?;
        let v = run.view();
        if v.state == State::Finished {
            return Err(wrong_state(&v, "Changing the ladder mode"));
        }
        if v.mode != mode {
            let by = self.sender(conn).await;
            run.ask(|reply| Cmd::Mode { mode, by, reply }, wait_for(&run))
                .await?;
        }
        Ok(json!({"mode": view::mode_name(mode)}))
    }

    /// `random.stop` and `random.abort`: open to every connection.
    async fn random_end(&self, conn: &Conn, abort: bool) -> Result<Value, MethodError> {
        let (run, by) = {
            let inner = self.inner.lock().await;
            let Some(run) = inner.random.clone() else {
                return Ok(view::state_json(None));
            };
            (run, inner.session.client_name(conn.id, &conn.peer))
        };
        if !run.view().state.is_live() {
            return Ok(view::state_json(Some(&run.view())));
        }
        run.ended_by(&by);
        if abort {
            run.signal(ABORT);
            let wait = wait_for(&run);
            let _ = run.ask(|reply| Cmd::Abort { by, reply }, wait).await;
        } else {
            stop_run(&run, "operator_stop", by, true).await;
        }
        Ok(view::state_json(Some(&run.shown(run.view()))))
    }

    async fn random_reset(&self, conn: &Conn) -> Result<Value, MethodError> {
        let mut inner = self.inner.lock().await;
        inner.session.require_controller(conn.id)?;
        let run = inner.need_run()?;
        if run.view().state.is_busy() {
            inner.run_active()?;
        }
        let by = inner.session.client_name(conn.id, &conn.peer);
        close_armed(&run, "reset", by).await;
        let cfg = rconfig::parse(&run.config)?;
        let table_report = table::validate(&inner.table.table, &inner.ctx());
        if !table_report.errors.is_empty() {
            return Err(table_invalid(&table_report, "on this station"));
        }
        let (report, derived) = cfg.check(&inner.table.table);
        let Some(derived) = derived else {
            return Err(rrun::config_invalid(&report));
        };
        let run = self.new_run(&mut inner, cfg, &derived)?;
        let v = run.view();
        Ok(view::state_json(Some(&v)))
    }

    async fn random_clear(&self, conn: &Conn) -> Result<Value, MethodError> {
        let mut inner = self.inner.lock().await;
        inner.session.require_controller(conn.id)?;
        if let Some(run) = &inner.random {
            if run.view().state.is_busy() {
                inner.run_active()?;
            }
        }
        if let Some(run) = inner.random.clone() {
            let by = inner.session.client_name(conn.id, &conn.peer);
            close_armed(&run, "cleared", by).await;
        }
        inner.random = None;
        let state = view::state_json(None);
        inner.state_key = view::state_key(None);
        self.emit("random.state", state.clone());
        Ok(state)
    }

    async fn random_log(&self, params: &Map<String, Value>) -> Result<Value, MethodError> {
        let since = match params.get("since") {
            None | Some(Value::Null) => 0,
            Some(v) => v.as_u64().ok_or_else(|| {
                MethodError::bad_params("since", "\"since\" is a whole number from 0")
            })?,
        };
        let inner = self.inner.lock().await;
        let (entries, next) = match &inner.random {
            Some(r) => r.log_since(since),
            None => (Vec::new(), 0),
        };
        Ok(json!({
            "entries": entries.iter().map(|e| e.to_json()).collect::<Vec<_>>(),
            "next": next,
        }))
    }

    // ---- sim.* (superseded for running tests; the Simulate workspace's demos) ------

    async fn sim_start(
        self: &Arc<Self>,
        params: &Map<String, Value>,
    ) -> Result<Value, MethodError> {
        let profile_id = protocol::param_str(params, "profile")?.ok_or_else(|| {
            MethodError::bad_request(format!(
                "sim.start needs \"profile\"; sim.profiles lists them ({})",
                profiles::ids().join(", ")
            ))
        })?;
        let profile = profiles::find(profile_id).ok_or_else(|| {
            MethodError::not_found(format!(
                "no profile named \"{profile_id}\"; sim.profiles lists the ones that exist ({})",
                profiles::ids().join(", ")
            ))
        })?;
        let request = RunRequest {
            profile,
            level_db: protocol::param_f64(params, "level_db")?.unwrap_or(0.0),
            speed: protocol::param_f64(params, "speed")?.unwrap_or(1.0),
            duration_s: protocol::param_f64(params, "duration_s")?
                .unwrap_or(sim::DEFAULT_DURATION_S),
        };
        request.validate().map_err(MethodError::bad_request)?;

        let mut inner = self.inner.lock().await;
        if inner.mimo_live()
            || inner.shock_live()
            || inner.srs_live()
            || inner.sine_live()
            || inner.mixed_live()
            || inner.mimo_mixed_live()
            || inner.twr_live()
            || inner.explorer_live()
            || inner.recorder_live()
            || inner.playback_live()
            || inner.modal_test_live()
            || inner.mimo_shock_live()
            || inner.mimo_sine_live()
            || inner.mimo_twr_live()
        {
            inner.run_active()?;
        }
        if let Some(r) = &inner.random {
            if r.view().state.is_live() {
                return Err(MethodError::named(
                    ErrorCode::Refused,
                    "run_active",
                    format!(
                        "Run {} holds the station; stop it before starting a simulation.",
                        r.id
                    ),
                )
                .with_detail(json!({"run_id": r.id})));
            }
        }
        if let Some(run) = &inner.sim.run {
            if !run.is_finished() {
                return Err(MethodError::named(
                    ErrorCode::Refused,
                    "run_active",
                    format!("run {} is still running; stop it first", run.run_id()),
                )
                .with_detail(json!({"run_id": run.run_id()})));
            }
        }
        inner.sim.started += 1;
        let run_id = format!("sim-{}-{}", unix_ms(), inner.sim.started);
        let echo = json!({
            "profile": request.profile.id,
            "level_db": request.level_db,
            "speed": request.speed,
            "duration_s": request.duration_s,
        });
        let run = tokio::task::spawn_blocking(move || SimRun::start(run_id, request))
            .await
            .map_err(|e| MethodError::internal(format!("the run start task failed: {e}")))?
            .map_err(MethodError::refused)?;
        let run = Arc::new(run);
        inner.sim.run = Some(run.clone());
        drop(inner);
        self.spawn_display(run.clone());

        let mut result = json!({"run_id": run.run_id(), "source": "SIM"});
        if let (Value::Object(r), Value::Object(e)) = (&mut result, echo) {
            r.extend(e);
        }
        Ok(result)
    }

    async fn sim_stop(&self) -> Result<Value, MethodError> {
        let run = self.inner.lock().await.sim.run.clone();
        let Some(run) = run else {
            return Ok(json!({"state": "idle", "run_id": Value::Null}));
        };
        run.request_stop();
        let waiter = run.clone();
        let finished = tokio::task::spawn_blocking(move || waiter.wait(STOP_WAIT))
            .await
            .unwrap_or(false);
        if !finished {
            return Err(MethodError::internal(format!(
                "run {} did not stop within {} s; the stop request stands",
                run.run_id(),
                STOP_WAIT.as_secs()
            )));
        }
        Ok(json!({"state": run.protocol_state(), "run_id": run.run_id()}))
    }

    async fn sim_state(&self) -> Value {
        let run = self.inner.lock().await.sim.run.clone();
        match run {
            None => json!({"state": "idle", "run_id": Value::Null}),
            Some(run) => {
                let snap = run.snapshot();
                let finish = snap.finish.as_ref();
                json!({
                    "state": run.protocol_state(),
                    "run_id": run.run_id(),
                    "source": "SIM",
                    "profile": run.request().profile.id,
                    "phase": sim::phase_name(snap.phase),
                    "elapsed_s": crate::views::round_to(run.elapsed_s(), 3),
                    "level_db": crate::views::round_to(snap.level_db, 2),
                    "outcome": finish.map(|f| f.outcome.as_str()),
                    "reason": finish.map(|f| f.reason.clone()),
                })
            }
        }
    }

    /// Publish `random.display` for a `sim.*` run every [`DISPLAY_PERIOD`] until it
    /// has finished, then once more with the final state and the reason it ended.
    fn spawn_display(self: &Arc<Self>, run: Arc<SimRun>) {
        let svc = self.clone();
        tokio::spawn(async move {
            let mut tick = tokio::time::interval(DISPLAY_PERIOD);
            tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
            loop {
                tick.tick().await;
                let finished = run.is_finished();
                let mut arrays = Arrays::new();
                let data = run.display_data(&mut arrays);
                svc.emit_binary(DISPLAY_TOPIC, data, &arrays);
                if finished {
                    break;
                }
            }
        });
    }
}

/// How long to wait for a run to answer a request: three of its control loops and
/// a margin.
fn wait_for(run: &RandomRun) -> Duration {
    let loop_s = run.view().grid.loop_s.max(0.05);
    Duration::from_secs_f64(loop_s * 3.0 + 10.0)
}

/// The controlled stop (`random.stop` and the safe stop). During system
/// identification and the gate the station stops at the next block.
async fn stop_run(run: &RandomRun, outcome: &'static str, by: String, wait: bool) {
    let v = run.view();
    if !v.state.is_live() {
        return;
    }
    run.note_request_level();
    if v.state == State::Running && matches!(v.phase, "sysid" | "coherence_gate") {
        // Who sent it goes first: the signal alone ends the phase, as a stop whose
        // sender the run was not told of.
        run.note_stop(outcome, &by);
        run.signal(STOP);
    }
    // While the loop drives, the drive starts down at the next output block, not
    // at the end of the control loop in progress (2026-11-01, bench finding 2).
    if v.state == State::Running && matches!(v.phase, "engaged" | "full_level") {
        run.begin_stop(outcome, &by);
    }
    if wait {
        let w = wait_for(run);
        let _ = run
            .ask(
                |reply| Cmd::Stop {
                    outcome,
                    by,
                    reply: Some(reply),
                },
                w,
            )
            .await;
    } else {
        let _ = run.send(Cmd::Stop {
            outcome,
            by,
            reply: None,
        });
    }
}

/// End an armed run that `random.reset` or `random.clear` replaces, as `outcome`:
/// its record closes with that end and a log entry naming who, rather than being
/// left as a run that did not end. Nothing else is live when these are allowed.
async fn close_armed(run: &RandomRun, outcome: &'static str, by: String) {
    if run.view().state != State::Armed {
        return;
    }
    let _ = run
        .ask(
            |reply| Cmd::Stop {
                outcome,
                by,
                reply: Some(reply),
            },
            wait_for(run),
        )
        .await;
}

/// The refusal of a method that could start or raise a drive once shutdown has begun.
fn shutting_down() -> MethodError {
    MethodError::named(
        ErrorCode::Refused,
        "shutting_down",
        "The control service is shutting down: it is stopping any run and starts none.",
    )
}

fn wrong_state(v: &RunView, verb: &str) -> MethodError {
    MethodError::named(
        ErrorCode::Refused,
        "wrong_state",
        format!(
            "{verb} does not apply while the run is {} ({}).",
            v.state.name(),
            v.phase.replace('_', " ")
        ),
    )
    .with_detail(json!({"state": v.state.name(), "phase": v.phase}))
}

fn table_invalid(report: &table::Report, what: &str) -> MethodError {
    let n = report.errors.len();
    MethodError::named(
        ErrorCode::BadRequest,
        "table_invalid",
        format!(
            "The channel table has {n} error{}, {what}.",
            if n == 1 { "" } else { "s" }
        ),
    )
    .with_detail(report.to_json())
}

/// Accept connections until the listener fails.
pub async fn serve(listener: TcpListener, service: Arc<Service>) -> std::io::Result<()> {
    service.start_background();
    loop {
        let (stream, peer) = listener.accept().await?;
        let service = service.clone();
        tokio::spawn(async move {
            if let Err(e) = connection(stream, peer.to_string(), service, None, None).await {
                eprintln!("sds-control: connection ended: {e}");
            }
        });
    }
}

/// Accept connections on `listener` as the agent client `client`, until the
/// listener fails. The loopback seam the wire tests drive an agent connection
/// through; the station's own agent listener is the only one that serves agents.
#[doc(hidden)]
pub async fn serve_as_agent(
    listener: TcpListener,
    service: Arc<Service>,
    client: AgentClient,
) -> std::io::Result<()> {
    service.start_background();
    loop {
        let (stream, peer) = listener.accept().await?;
        let service = service.clone();
        let client = client.clone();
        tokio::spawn(async move {
            if let Err(e) = connection(stream, peer.to_string(), service, Some(client), None).await
            {
                eprintln!("sds-control: connection ended: {e}");
            }
        });
    }
}

/// As [`serve_as_agent`], every connection named as arriving from `peer`: the seam
/// the wire tests drive an agent on another computer through (a walk-away hand-off
/// refuses one on this computer). Never used by the service.
#[doc(hidden)]
pub async fn serve_as_agent_from(
    listener: TcpListener,
    service: Arc<Service>,
    client: AgentClient,
    peer: std::net::SocketAddr,
) -> std::io::Result<()> {
    service.start_background();
    loop {
        let (stream, _) = listener.accept().await?;
        let service = service.clone();
        let client = client.clone();
        tokio::spawn(async move {
            if let Err(e) = connection(stream, peer.to_string(), service, Some(client), None).await
            {
                eprintln!("sds-control: connection ended: {e}");
            }
        });
    }
}

/// One connection, on either listener: a person's (`agent` `None`) or an agent
/// client's, with the seat setting it is dropped by once the setting no longer
/// admits it (`seat`; [`agent_methods::dropped_by_seat`]).
async fn connection<S>(
    stream: S,
    peer: String,
    service: Arc<Service>,
    agent: Option<AgentClient>,
    mut seat: Option<watch::Receiver<Arc<SeatSummary>>>,
) -> Result<(), Box<tokio_tungstenite::tungstenite::Error>>
where
    S: tokio::io::AsyncRead + tokio::io::AsyncWrite + Unpin + Send + 'static,
{
    let ws = tokio_tungstenite::accept_async(stream).await?;
    let (mut sink, mut source) = ws.split();
    sink.send(Message::Text(protocol::hello().to_string()))
        .await?;
    let conn = service.connect_as(peer, agent);

    // The writer owns the sink: responses and pings arrive on `out`, events on
    // `events`.
    let (out_tx, mut out_rx) = mpsc::channel::<Message>(64);
    let mut events = service.subscribe();
    let me = conn.id;
    let mine = service.clone();
    let writer = tokio::spawn(async move {
        loop {
            let msg = tokio::select! {
                m = out_rx.recv() => match m {
                    Some(m) => m,
                    None => break,
                },
                e = events.recv() => match e {
                    Ok(frame) => match frame.to_message(me, |feed| mine.subscribed(me, feed)) {
                        Some(m) => m,
                        None => continue,
                    },
                    Err(broadcast::error::RecvError::Lagged(_)) => continue,
                    Err(broadcast::error::RecvError::Closed) => break,
                },
            };
            if sink.send(msg).await.is_err() {
                break;
            }
        }
        let _ = sink.close().await;
    });

    // The heartbeat: a ping every `heartbeat`; three with nothing inbound and the
    // connection is treated as gone.
    let heartbeat = service.opts.heartbeat;
    let mut ping = tokio::time::interval_at(tokio::time::Instant::now() + heartbeat, heartbeat);
    ping.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
    let mut last_inbound = Instant::now();
    let mut goodbye = false;
    loop {
        let msg = tokio::select! {
            m = source.next() => m,
            _ = agent_methods::dropped_by_seat(conn.agent.as_ref(), &mut seat) => {
                // The seat setting no longer admits this client: a goodbye, so a
                // seat it held goes back at once to the person who handed it off
                // (`Service::agent_released`).
                goodbye = true;
                break;
            }
            _ = ping.tick() => {
                if last_inbound.elapsed() > heartbeat * session::MISSED_HEARTBEATS {
                    break;
                }
                if out_tx.send(Message::Ping(Vec::new())).await.is_err() {
                    break;
                }
                continue;
            }
        };
        let Some(Ok(msg)) = msg else { break };
        last_inbound = Instant::now();
        let message = match msg {
            Message::Text(text) => codec::decode_text(&text),
            Message::Binary(bytes) => codec::decode(&bytes).map(|d| d.message),
            Message::Close(_) => {
                goodbye = true;
                break;
            }
            _ => continue,
        };
        let service = service.clone();
        let out = out_tx.clone();
        let conn = conn.clone();
        tokio::spawn(async move {
            let (reply, arrays) = match message {
                Err(e) => (
                    protocol::error_response(
                        protocol::UNREADABLE_ID,
                        &MethodError::bad_request(format!("the frame could not be decoded: {e}")),
                    ),
                    Arrays::new(),
                ),
                Ok(message) => match protocol::parse_request(&message) {
                    Err((id, e)) => (protocol::error_response(id, &e), Arrays::new()),
                    Ok(Request { id, method, params }) => {
                        match service.call(&conn, &method, &params).await {
                            Ok((result, arrays)) => (protocol::response(id, result), arrays),
                            Err(e) => (protocol::error_response(id, &e), Arrays::new()),
                        }
                    }
                },
            };
            let frame = match codec::encode_frame(&reply, &arrays) {
                Ok(Frame::Text(t)) => Message::Text(t),
                Ok(Frame::Binary(b)) => Message::Binary(b),
                Err(e) => Message::Text(
                    protocol::error_response(
                        protocol::UNREADABLE_ID,
                        &MethodError::internal(format!("the reply could not be encoded: {e}")),
                    )
                    .to_string(),
                ),
            };
            let _ = out.send(frame).await;
        });
    }
    service.disconnected(&conn, goodbye).await;
    drop(out_tx);
    let _ = writer.await;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Who receives which live frame: `random.live` only a connection on the
    /// default subscription, `random.data` only its own connection while that
    /// connection is subscribed (so nothing built for a subscription it has just
    /// given up reaches it after the answer).
    #[test]
    fn live_frames_reach_only_the_connections_they_are_for() {
        let live = Out::Live(vec![1]);
        assert!(live.to_message(7, |_| false).is_some());
        assert!(live.to_message(7, |_| true).is_none());
        let data = Out::To(7, Feed::Random, vec![2]);
        assert!(data.to_message(7, |_| true).is_some());
        assert!(
            data.to_message(8, |_| true).is_none(),
            "another connection's data"
        );
        assert!(
            data.to_message(7, |_| false).is_none(),
            "data for a connection back on the default"
        );
        let text = Out::Text("x".into());
        assert!(text.to_message(7, |_| true).is_some());
        assert!(text.to_message(7, |_| false).is_some());
        // A MIMO frame reaches its connection only while it holds a MIMO subscription,
        // whatever its Random subscription.
        let mimo = Out::To(7, Feed::Mimo, vec![3]);
        assert!(mimo.to_message(7, |f| f == Feed::Mimo).is_some());
        assert!(mimo.to_message(7, |f| f == Feed::Random).is_none());
        assert!(
            live.to_message(7, |f| f == Feed::Mimo).is_some(),
            "a MIMO subscription leaves random.live alone"
        );
    }
}
