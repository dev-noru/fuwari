use smithay_client_toolkit::{
    compositor::{CompositorHandler, CompositorState, Region},
    shm::{Shm, ShmHandler, slot::{Buffer, SlotPool}},
    output::{OutputHandler, OutputState},
    registry::{ProvidesRegistryState, RegistryState},
    registry_handlers,
    seat::{SeatHandler, SeatState, Capability},
    seat::pointer::{CursorIcon, PointerHandler, PointerEvent, ThemeSpec, ThemedPointer},
    shell::wlr_layer::{
        Anchor, KeyboardInteractivity, Layer, LayerShell, LayerShellHandler, LayerSurface, LayerSurfaceConfigure,
    },
    shell::WaylandSurface,
    subcompositor::SubcompositorState,
    delegate_subcompositor, delegate_compositor, delegate_output, delegate_registry, delegate_layer, delegate_shm, delegate_seat, delegate_pointer,
};
use wayland_client::{
    globals::registry_queue_init,
    protocol::wl_output::WlOutput,
    protocol::wl_seat::WlSeat,
    protocol::wl_shm,
    protocol::wl_subsurface::WlSubsurface,
    protocol::wl_surface::WlSurface,
    Connection, Dispatch, QueueHandle,
};
use wayland_protocols::wp::viewporter::client::{
    wp_viewport::{self, WpViewport},
    wp_viewporter::{self, WpViewporter},
};
use std::num::NonZeroU32;
use std::sync::atomic::Ordering;
use std::sync::Arc;
use std::time::{Duration, Instant};

// BTN_LEFT from linux/input-event-codes.h. Any other button cancels the drag.
const BTN_LEFT: u32 = 272;

/// Clicks this soon after freezing do not close the frozen screen. The click
/// that asked for it, or a tap the desktop makes out of the finger lifting
/// afterwards, can still be on its way.
const FREEZE_GUARD: Duration = Duration::from_millis(500);

/// Which layer the frozen screen goes on.
///
/// Normally the overlay layer, where whatever opens later, like the popup,
/// ends up on top. KWin does it the other way round: a surface that does not
/// take the focus opens *below* the focused one in the same layer, and the
/// focused one is the frozen screen. One layer down solves that, and it still
/// covers the game, since KWin lowers a fullscreen window that is not focused.
/// Other compositors keep fullscreen windows above that layer regardless.
fn frozen_layer() -> Layer {
    let on_kwin = std::env::var("XDG_CURRENT_DESKTOP")
        .is_ok_and(|names| names.split(':').any(|n| n.eq_ignore_ascii_case("KDE")));
    if on_kwin { Layer::Top } else { Layer::Overlay }
}

/// The still picture shown while the screen is frozen.
///
/// A subsurface placed *below* the OCR surface, rather than pixels painted into
/// it, for two reasons. The OCR surface is drawn in logical pixels, so on a
/// scaled monitor the picture would come out blurry; and the compositor is
/// obliged to keep a subsurface in its place, whereas two separate layer
/// surfaces have no guaranteed order.
struct Backdrop {
    subsurface: WlSubsurface,
    surface: WlSurface,
    viewport: Option<WpViewport>,
    width: u32,
    height: u32,
    /// RGB888. Emptied once it has been copied into the buffer.
    data: Vec<u8>,
    /// Held only so the memory outlives the compositor's use of it.
    shown: Option<(SlotPool, Buffer)>,
}

impl Drop for Backdrop {
    fn drop(&mut self) {
        if let Some(viewport) = self.viewport.take() {
            viewport.destroy();
        }
        self.subsurface.destroy();
        self.surface.destroy();
    }
}

pub struct OverlayState {
    registry_state: RegistryState,
    output_state: OutputState,
    compositor_state: CompositorState,
    layer_shell: LayerShell,
    // OCR highlight surface
    layer_surface: Option<LayerSurface>,
    first_configure: bool,
    pool: Option<SlotPool>,
    /// Reused across draws. SlotPool::create_buffer takes a fresh slot every
    /// call and doubles the pool whenever one will not fit, and it never
    /// shrinks -- so allocating per draw grows without bound once drawing
    /// happens on every hover rather than only when the text changes.
    buffer: Option<Buffer>,
    buffer_dims: (u32, u32),
    // Frozen screen. While frozen, layer_surface takes the pointer everywhere
    // and holds the keyboard, instead of taking only the OCR regions.
    frozen: bool,
    backdrop: Option<Backdrop>,
    /// Whether the OCR overlay was up before freezing, so it can be put back.
    freeze_over_overlay: bool,
    /// The closing click has been pressed but not released. The surface stays
    /// up until the release so that it cannot reach the game.
    freeze_closing: bool,
    frozen_at: Instant,
    /// Set while a window of Fuwari's is open on top: a click beside it should
    /// not take the picture away and hand the mouse back to the game.
    freeze_held: bool,
    subcompositor: Option<SubcompositorState>,
    viewporter: Option<WpViewporter>,
    // Region select surface
    select_surface: Option<LayerSurface>,
    first_select_configure: bool,
    select_pool: Option<SlotPool>,
    select_buffer: Option<Buffer>,
    region_select: bool,
    drag_start: Option<(f64, f64)>,
    drag_current: (f64, f64),
    // Window drag surface
    //
    // A separate full-screen layer surface that does NOT move. Because it is
    // stationary its surface-local pointer coordinates are screen coordinates,
    // which is the whole reason this exists rather than living in QML: a
    // surface cannot measure a drag of itself without chasing its own tail.
    drag_surface: Option<LayerSurface>,
    first_drag_configure: bool,
    drag_pool: Option<SlotPool>,
    drag_buffer: Option<Buffer>,
    drag_active: bool,
    /// set once the user has committed or cancelled; the ghost freezes and we
    /// wait for the button release before unmapping, so the release cannot leak
    /// through to whatever is underneath.
    drag_done: bool,
    drag_size: (i32, i32),
    drag_pos: (i32, i32),
    /// cursor offset within the window at the moment the toolbar was pressed,
    /// measured by QML in the toolbar's own (stationary) coordinates
    drag_grab: (i32, i32),
    // Ghost appearance, all in compositor logical pixels
    drag_color: (u8, u8, u8),
    drag_border: f32,
    drag_radius: f32,
    drag_fill: f32,
    // Shared
    seat_state: SeatState,
    pointer: Option<ThemedPointer>,
    pointer_pos: (f64, f64),
    evt_tx: Option<std::sync::mpsc::Sender<crate::types::Event>>,
    regions: Vec<crate::types::Region>,
    /// Index of the region under the pointer, so a move within one region
    /// doesn't re-fire and a lookup isn't repeated per pixel.
    hovered: Option<usize>,
    /// Recoloured pixels for the hovered token: (x, y, w, h, premultiplied
    /// ARGB). Sampled from the captured frame by the caller, so it lines up
    /// with the glyphs underneath exactly.
    highlight: Option<(i32, i32, i32, i32, Vec<u8>)>,
    /// Development aid only; see Command::SetDebugBoxes.
    debug_boxes: bool,
    debug_color: (u8, u8, u8),
    shm: Shm,
    width: u32,
    height: u32,
    screen: Arc<crate::event_loop::ScreenSize>,
    /// The output Fuwari's window sits on, by name. Set from QML via
    /// Command::SetOutputName. `None` means "not told yet", in which case
    /// adopt_output_size falls back to last-seen -- fine on one monitor,
    /// arbitrary on several.
    target_output_name: Option<String>,
    /// The wl_output matching `target_output_name`, once one has been seen.
    /// Every layer surface is anchored to this so they cannot land on
    /// different monitors and disagree about the screen size.
    target_output: Option<WlOutput>,
    qh: QueueHandle<OverlayState>,
    exit: bool,
}

delegate_compositor!(OverlayState);
delegate_subcompositor!(OverlayState);
delegate_output!(OverlayState);
delegate_registry!(OverlayState);
delegate_layer!(OverlayState);
delegate_seat!(OverlayState);
delegate_pointer!(OverlayState);

// Neither of these ever sends an event, but the bindings need the impls.
impl Dispatch<WpViewporter, ()> for OverlayState {
    fn event(_: &mut Self, _: &WpViewporter, _: wp_viewporter::Event, _: &(), _: &Connection, _: &QueueHandle<Self>) {}
}
impl Dispatch<WpViewport, ()> for OverlayState {
    fn event(_: &mut Self, _: &WpViewport, _: wp_viewport::Event, _: &(), _: &Connection, _: &QueueHandle<Self>) {}
}

impl ShmHandler for OverlayState {
    fn shm_state(&mut self) -> &mut Shm { &mut self.shm }
}
delegate_shm!(OverlayState);

impl CompositorHandler for OverlayState {
    fn scale_factor_changed(&mut self, _conn: &Connection, _qh: &QueueHandle<Self>, _surface: &wayland_client::protocol::wl_surface::WlSurface, _new_factor: i32) {}
    fn transform_changed(&mut self, _conn: &Connection, _qh: &QueueHandle<Self>, _surface: &wayland_client::protocol::wl_surface::WlSurface, _new_transform: wayland_client::protocol::wl_output::Transform) {}

    // Frame callback: the compositor is ready for the next frame.
    // Drives a refresh-rate-throttled redraw for whichever overlay is live.
    fn frame(&mut self, _conn: &Connection, qh: &QueueHandle<Self>, surface: &wayland_client::protocol::wl_surface::WlSurface, _time: u32) {
        if self.drag_active {
            let is_drag = self.drag_surface.as_ref()
                .map_or(false, |s| s.wl_surface() == surface);
            if is_drag {
                self.draw_drag(qh);
                return;
            }
        }
        if self.region_select {
            let is_select = self.select_surface.as_ref()
                .map_or(false, |s| s.wl_surface() == surface);
            if is_select {
                self.draw_selection(qh);
            }
        }
    }
}

impl OutputHandler for OverlayState {
    fn output_state(&mut self) -> &mut OutputState { &mut self.output_state }
    fn new_output(&mut self, _conn: &Connection, _qh: &QueueHandle<Self>, output: WlOutput) {
        self.adopt_output_size(&output);
    }
    fn update_output(&mut self, _conn: &Connection, _qh: &QueueHandle<Self>, output: WlOutput) {
        self.adopt_output_size(&output);
    }
    fn output_destroyed(&mut self, _conn: &Connection, _qh: &QueueHandle<Self>, _output: WlOutput) {}
}

impl ProvidesRegistryState for OverlayState {
    fn registry(&mut self) -> &mut RegistryState { &mut self.registry_state }
    registry_handlers![OutputState, SeatState];
}

impl LayerShellHandler for OverlayState {
    fn closed(&mut self, _conn: &Connection, _qh: &QueueHandle<Self>, _layer: &LayerSurface) {}

    fn configure(&mut self, _conn: &Connection, qh: &QueueHandle<Self>, layer: &LayerSurface, configure: LayerSurfaceConfigure, _serial: u32) {
        let new_w = NonZeroU32::new(configure.new_size.0).map_or(self.width, NonZeroU32::get);
        let new_h = NonZeroU32::new(configure.new_size.1).map_or(self.height, NonZeroU32::get);
        self.width = new_w;
        self.height = new_h;

        // Only publish this as *the* screen size if we have no better answer
        // yet. adopt_output_size knows the origin as well and is authoritative;
        // configure only knows a size, and previously every surface wrote here
        // unconditionally, so three surfaces could each overwrite the others.
        if !self.screen.valid.load(Ordering::Relaxed) && new_w > 0 && new_h > 0 {
            self.screen.width.store(new_w, Ordering::Relaxed);
            self.screen.height.store(new_h, Ordering::Relaxed);
            self.screen.valid.store(true, Ordering::Relaxed);
        }

        let is_drag = self.drag_surface.as_ref()
            .map_or(false, |s| s.wl_surface() == layer.wl_surface());
        let is_select = self.select_surface.as_ref()
            .map_or(false, |s| s.wl_surface() == layer.wl_surface());

        if is_drag {
            if self.first_drag_configure {
                self.first_drag_configure = false;
                self.draw_drag(qh);
            }
        } else if is_select {
            if self.first_select_configure {
                self.first_select_configure = false;
                self.draw_selection(qh);
            }
        } else if self.first_configure {
            self.first_configure = false;
            // Queued on the subsurface now and shown by draw()'s commit, so
            // the picture and the overlay appear in the same frame.
            self.draw_backdrop();
            // Regions may have been set while unconfigured; apply them now.
            self.update_input_region();
            self.draw(qh);
        }
    }
}

impl SeatHandler for OverlayState {
    fn seat_state(&mut self) -> &mut SeatState { &mut self.seat_state }
    fn new_seat(&mut self, _conn: &Connection, _qh: &QueueHandle<Self>, _seat: WlSeat) {}
    fn remove_seat(&mut self, _conn: &Connection, _qh: &QueueHandle<Self>, _seat: WlSeat) {}

    fn new_capability(&mut self, _conn: &Connection, qh: &QueueHandle<Self>, seat: WlSeat, capability: Capability) {
        if capability == Capability::Pointer && self.pointer.is_none() {
            let cursor_surface = self.compositor_state.create_surface(qh);
            self.pointer = Some(
                self.seat_state
                    .get_pointer_with_theme(qh, &seat, self.shm.wl_shm(), cursor_surface, ThemeSpec::System)
                    .expect("failed to create pointer"),
            );
        }
    }

    fn remove_capability(&mut self, _conn: &Connection, _qh: &QueueHandle<Self>, _seat: WlSeat, capability: Capability) {
        if capability == Capability::Pointer {
            self.pointer = None; // dropping it releases the pointer
        }
    }
}

impl PointerHandler for OverlayState {
    fn pointer_frame(
        &mut self,
        conn: &Connection,
        _qh: &QueueHandle<Self>,
        _pointer: &wayland_client::protocol::wl_pointer::WlPointer,
        events: &[PointerEvent],
    ) {
        use smithay_client_toolkit::seat::pointer::PointerEventKind::*;
        for event in events {
            // Which of our surfaces is this event for? The drag overlay must
            // only react to its own events, never to the region-select ones.
            let on_drag = self.drag_active
                && self.drag_surface.as_ref()
                    .map_or(false, |s| s.wl_surface() == &event.surface);
            let on_ocr = !on_drag
                && !self.region_select
                && self.layer_surface.as_ref()
                    .map_or(false, |s| s.wl_surface() == &event.surface);

            match event.kind {
                Enter { .. } => {
                    // Whoever has the pointer decides what it looks like, and
                    // until we say so it keeps the last look it was given.
                    // Over a game that hides its cursor, that is no cursor.
                    if let Some(pointer) = &self.pointer {
                        if let Err(e) = pointer.set_cursor(conn, CursorIcon::Default) {
                            eprintln!("fuwari: could not show the cursor: {e}");
                        }
                    }
                    if on_drag {
                        // First event we get: the implicit grab from the
                        // toolbar press has ended and focus is finally ours.
                        self.move_ghost(event.position);
                    } else if self.region_select {
                        self.drag_current = event.position;
                    } else if on_ocr {
                        self.update_hover(event.position);
                    }
                }
                Leave { .. } => {
                    if on_ocr {
                        self.update_hover((-1.0, -1.0));
                    }
                }
                Motion { .. } => {
                    self.pointer_pos = event.position;
                    if on_drag {
                        self.move_ghost(event.position);
                    } else if self.region_select {
                        // Just record position; the frame-callback loop redraws.
                        self.drag_current = event.position;
                    } else if on_ocr {
                        self.update_hover(event.position);
                    }
                }
                Press { button, .. } => {
                    if on_drag {
                        if self.drag_done {
                            continue;
                        }
                        if button == BTN_LEFT {
                            self.move_ghost(event.position);
                            self.finish_drag(false);
                        } else {
                            self.finish_drag(true);
                        }
                    } else if self.region_select {
                        if button == BTN_LEFT {
                            self.drag_start = Some(event.position);
                            self.drag_current = event.position;
                        }
                    } else if on_ocr
                        && self.frozen
                        && self.hit_test(event.position.0, event.position.1).is_none()
                    {
                        if button == BTN_LEFT && !self.freeze_held
                            && self.frozen_at.elapsed() >= FREEZE_GUARD {
                            self.freeze_closing = true;
                        }
                    } else {
                        let (x, y) = self.pointer_pos;
                        for region in &self.regions {
                            if x >= region.x as f64
                                && x <= (region.x + region.width) as f64
                                && y >= region.y as f64
                                && y <= (region.y + region.height) as f64
                            {
                                if let Some(tx) = &self.evt_tx {
                                    tx.send(crate::types::Event::Click(region.index)).ok();
                                }
                                break;
                            }
                        }
                    }
                }
                Release { button, .. } => {
                    if on_drag {
                        // Unmap only once the button is up, so the drop click
                        // cannot fall through onto the window underneath.
                        if self.drag_done {
                            self.stop_drag();
                        }
                    } else if self.freeze_closing && button == BTN_LEFT {
                        self.unfreeze();
                        if let Some(tx) = &self.evt_tx {
                            tx.send(crate::types::Event::Unfrozen).ok();
                        }
                    } else if self.region_select && button == BTN_LEFT {
                        if let Some((sx, sy)) = self.drag_start.take() {
                            let (ex, ey) = self.drag_current;
                            let x = sx.min(ex) as i32;
                            let y = sy.min(ey) as i32;
                            let w = (sx - ex).abs() as i32;
                            let h = (sy - ey).abs() as i32;
                            // A drag scopes the capture to a box. A click
                            // without a drag takes the whole screen, which is
                            // what menus and scattered UI text need -- they
                            // are not in one place to draw a box around.
                            let region_str = if w > 4 && h > 4 {
                                format!("{},{} {}x{}", x, y, w, h)
                            } else {
                                format!("0,0 {}x{}", self.width, self.height)
                            };
                            if let Some(tx) = &self.evt_tx {
                                tx.send(crate::types::Event::RegionSelected(region_str)).ok();
                            }
                        }
                        self.stop_region_select();
                    }
                }
                _ => {}
            }
        }
    }
}

impl OverlayState {
    /// Tell the crate which monitor Fuwari's window is on. Re-scans every
    /// output already known, since the name usually arrives after the
    /// compositor has finished advertising them.
    pub fn set_output_name(&mut self, name: String) {
        if self.target_output_name.as_deref() == Some(name.as_str()) {
            return;
        }
        self.target_output_name = Some(name);
        self.target_output = None;
        let known: Vec<WlOutput> = self.output_state.outputs().collect();
        for output in &known {
            self.adopt_output_size(output);
        }
        // An empty list is the ordinary startup ordering: the name arrives
        // from Qt before the compositor has finished advertising outputs, and
        // new_output matches moments later. Warning on it would send anyone
        // reading a bug report chasing a failure that resolved itself.
        if self.target_output.is_none() && !known.is_empty() {
            let names: Vec<String> = known
                .iter()
                .filter_map(|o| self.output_state.info(o))
                .map(|i| i.name.unwrap_or_else(|| "<unnamed>".to_string()))
                .collect();
            eprintln!(
                "fuwari: no output named {:?}; known outputs: {:?}",
                self.target_output_name, names
            );
        }
    }

    /// Record the geometry of `output` if it is the one we care about.
    ///
    /// Two things this must get right that the previous version did not: it
    /// only accepts the *named* output rather than whichever arrived last, and
    /// it records the output's origin as well as its size, because a second
    /// monitor's top-left is not (0, 0).
    fn adopt_output_size(&mut self, output: &WlOutput) {
        let Some(info) = self.output_state.info(output) else {
            return;
        };

        // Only the named output counts. An unnamed output is accepted as a
        // fallback: some compositors omit xdg-output names, and a slightly
        // wrong monitor beats no geometry at all.
        if let Some(want) = self.target_output_name.as_deref() {
            match info.name.as_deref() {
                Some(name) if name != want => return,
                _ => {}
            }
        }

        // logical_size comes from xdg-output, which is optional and may never
        // arrive -- this is why some users sat at 0x0 forever. Fall back to the
        // current mode divided by the scale factor.
        let (w, h) = match info.logical_size {
            Some((w, h)) if w > 0 && h > 0 => (w, h),
            _ => {
                let mode = info
                    .modes
                    .iter()
                    .find(|m| m.current)
                    .or_else(|| info.modes.first());
                let Some(mode) = mode else {
                    eprintln!(
                        "fuwari: output {:?} reported neither logical_size nor any mode",
                        info.name
                    );
                    return;
                };
                let scale = if info.scale_factor > 0 { info.scale_factor } else { 1 };
                let (pw, ph) = mode.dimensions;
                if pw <= 0 || ph <= 0 {
                    eprintln!("fuwari: output {:?} reported a zero-sized mode", info.name);
                    return;
                }
                eprintln!(
                    "fuwari: output {:?} has no xdg-output logical size; \
                     deriving {}x{} from mode {}x{} at scale {}",
                    info.name, pw / scale, ph / scale, pw, ph, scale
                );
                (pw / scale, ph / scale)
            }
        };

        // logical_position is also xdg-output only; `location` comes from the
        // core wl_output geometry event and is always present.
        let (ox, oy) = info.logical_position.unwrap_or(info.location);

        self.width = w as u32;
        self.height = h as u32;
        self.screen.width.store(w as u32, Ordering::Relaxed);
        self.screen.height.store(h as u32, Ordering::Relaxed);
        self.screen.x.store(ox, Ordering::Relaxed);
        self.screen.y.store(oy, Ordering::Relaxed);
        self.screen.valid.store(true, Ordering::Relaxed);
        self.target_output = Some(output.clone());
    }

    // --- OCR highlight surface methods (unchanged) ---

    /// Index of the first region containing the point, in surface-local
    /// logical pixels. Half-open on the far edges so touching rectangles do
    /// not both claim a boundary pixel.
    fn hit_test(&self, x: f64, y: f64) -> Option<usize> {
        self.regions
            .iter()
            .find(|r| {
                x >= r.x as f64
                    && x < (r.x + r.width) as f64
                    && y >= r.y as f64
                    && y < (r.y + r.height) as f64
            })
            .map(|r| r.index)
    }

    /// Emits only on transitions, so moving within one word is silent.
    fn update_hover(&mut self, pos: (f64, f64)) {
        let hit = self.hit_test(pos.0, pos.1);
        if hit == self.hovered {
            return;
        }
        self.hovered = hit;
        if let Some(tx) = &self.evt_tx {
            match hit {
                Some(i) => tx.send(crate::types::Event::HoverEnter(i)).ok(),
                None => tx.send(crate::types::Event::HoverExit).ok(),
            };
        }
    }

    pub fn set_regions(&mut self, regions: Vec<crate::types::Region>) {
        self.regions = regions;
        // The old index means nothing against the new set.
        self.hovered = None;
        self.update_input_region();
        let qh = self.qh.clone();
        self.draw(&qh);
    }

    pub fn show(&mut self) {
        if self.frozen {
            // The surface is in use; put the overlay up once it is free.
            self.freeze_over_overlay = true;
            return;
        }
        self.map_overlay();
    }

    fn map_overlay(&mut self) {
        let qh = self.qh.clone();
        let surface = self.compositor_state.create_surface(&qh);
        let output = self.target_output.clone();
        let layer_surface = self.layer_shell.create_layer_surface(
            &qh,
            surface,
            if self.frozen { frozen_layer() } else { Layer::Overlay },
            Some("fuwari_overlay"),
            output.as_ref(),
        );
        layer_surface.set_anchor(Anchor::TOP | Anchor::BOTTOM | Anchor::LEFT | Anchor::RIGHT);
        // Anchored to all four edges, so 0 means "compositor, you tell us".
        // Passing a stale self.width is what let a zero propagate forever.
        layer_surface.set_size(0, 0);
        layer_surface.set_exclusive_zone(-1);
        // Taking the keyboard is what frees the cursor when frozen: a game's
        // pointer lock only holds while its own window has focus.
        layer_surface.set_keyboard_interactivity(if self.frozen {
            KeyboardInteractivity::Exclusive
        } else {
            KeyboardInteractivity::None
        });
        layer_surface.wl_surface().commit();
        self.layer_surface = Some(layer_surface);
        self.first_configure = true;
    }

    pub fn hide(&mut self) {
        self.frozen = false;
        self.backdrop = None;
        self.freeze_over_overlay = false;
        self.freeze_closing = false;
        self.layer_surface = None;
        self.first_configure = true;
    }

    // --- Frozen screen ---

    /// Show a still picture of the output and take input away from the game.
    ///
    /// This replaces the overlay's surface rather than changing it. KWin gives
    /// a surface focus when it appears wanting the keyboard, but does not take
    /// focus back when an existing one stops wanting it.
    pub fn freeze(&mut self, width: u32, height: u32, data: Vec<u8>) {
        if self.region_select || self.drag_active {
            return;
        }
        if width == 0 || height == 0
            || data.len() < width as usize * height as usize * 3
        {
            return;
        }
        if self.subcompositor.is_none() {
            eprintln!("fuwari: compositor has no wl_subcompositor; cannot freeze");
            return;
        }
        if !self.frozen {
            self.freeze_over_overlay = self.layer_surface.is_some();
        }
        self.frozen = true;
        self.frozen_at = Instant::now();
        self.freeze_held = false;
        self.freeze_closing = false;
        self.backdrop = None;
        // Whatever was recognised before describes a different frame.
        self.forget_text();
        self.map_overlay();

        let (Some(subcompositor), Some(parent)) = (&self.subcompositor, &self.layer_surface) else {
            return;
        };
        let parent = parent.wl_surface().clone();
        let (subsurface, surface) = subcompositor.create_subsurface(parent.clone(), &self.qh);
        subsurface.place_below(&parent);
        // The picture itself never takes the pointer, so that everything goes
        // to the OCR surface above it.
        if let Ok(empty) = Region::new(&self.compositor_state) {
            surface.set_input_region(Some(empty.wl_region()));
        }
        let viewport = self.viewporter.as_ref()
            .map(|v| v.get_viewport(&surface, &self.qh, ()));
        self.backdrop = Some(Backdrop {
            subsurface, surface, viewport, width, height, data, shown: None,
        });
    }

    /// Let another window of Fuwari's be used on top of the frozen screen.
    pub fn hold_freeze(&mut self, on: bool) {
        self.freeze_held = on && self.frozen;
    }

    /// Give the screen back, restoring the overlay if it was up before.
    pub fn unfreeze(&mut self) {
        if !self.frozen {
            return;
        }
        self.frozen = false;
        self.freeze_closing = false;
        self.backdrop = None;
        self.forget_text();
        self.layer_surface = None;
        self.first_configure = true;
        if std::mem::take(&mut self.freeze_over_overlay) {
            self.map_overlay();
        }
    }

    fn forget_text(&mut self) {
        self.regions.clear();
        self.highlight = None;
        if self.hovered.take().is_some() {
            if let Some(tx) = &self.evt_tx {
                tx.send(crate::types::Event::HoverExit).ok();
            }
        }
    }

    fn draw_backdrop(&mut self) {
        let (screen_w, screen_h) = (self.width, self.height);
        let Some(backdrop) = &mut self.backdrop else { return };
        if backdrop.data.is_empty() || screen_w == 0 || screen_h == 0 {
            return;
        }
        // With a viewport the buffer keeps every physical pixel and the
        // compositor maps it onto the output. Without one the buffer has to be
        // the output's logical size already.
        let (w, h) = if backdrop.viewport.is_some() {
            (backdrop.width, backdrop.height)
        } else {
            (screen_w, screen_h)
        };
        let Ok(mut pool) = SlotPool::new(w as usize * h as usize * 4, &self.shm) else {
            return;
        };
        let Ok((buffer, canvas)) =
            pool.create_buffer(w as i32, h as i32, w as i32 * 4, wl_shm::Format::Xrgb8888)
        else {
            return;
        };
        let (src_w, src_h) = (backdrop.width as usize, backdrop.height as usize);
        for (y, row) in canvas.chunks_exact_mut(w as usize * 4).enumerate() {
            let start = (y * src_h / h as usize) * src_w * 3;
            let src = &backdrop.data[start..start + src_w * 3];
            if src_w == w as usize {
                for (out, rgb) in row.chunks_exact_mut(4).zip(src.chunks_exact(3)) {
                    out.copy_from_slice(&[rgb[2], rgb[1], rgb[0], 255]);
                }
            } else {
                for (x, out) in row.chunks_exact_mut(4).enumerate() {
                    let rgb = &src[(x * src_w / w as usize) * 3..][..3];
                    out.copy_from_slice(&[rgb[2], rgb[1], rgb[0], 255]);
                }
            }
        }
        if let Some(viewport) = &backdrop.viewport {
            viewport.set_destination(screen_w as i32, screen_h as i32);
        }
        if buffer.attach_to(&backdrop.surface).is_err() {
            return;
        }
        backdrop.surface.damage_buffer(0, 0, w as i32, h as i32);
        backdrop.surface.commit();
        backdrop.data = Vec::new();
        backdrop.shown = Some((pool, buffer));
    }


    pub fn request_exit(&mut self) {
        self.exit = true;
    }

    pub fn should_exit(&self) -> bool {
        self.exit
    }

    fn update_input_region(&mut self) {
        // Deferred until the surface is configured; configure() reapplies.
        if self.first_configure {
            return;
        }
        let surface = match &self.layer_surface {
            Some(s) => s.wl_surface().clone(),
            None => return,
        };
        if self.frozen {
            // Everywhere, so a click on nothing closes the frozen screen
            // instead of landing on the game.
            surface.set_input_region(None);
            surface.commit();
            return;
        }
        let region = match Region::new(&self.compositor_state) {
            Ok(r) => r,
            Err(_) => return,
        };
        for r in &self.regions {
            region.add(r.x, r.y, r.width, r.height);
        }
        surface.set_input_region(Some(region.wl_region()));
        surface.commit();
    }

    pub fn set_highlight(&mut self, x: i32, y: i32, width: i32, height: i32, data: Vec<u8>) {
        if width <= 0 || height <= 0 || data.len() < (width as usize * height as usize * 4) {
            self.highlight = None;
        } else {
            self.highlight = Some((x, y, width, height, data));
        }
        let qh = self.qh.clone();
        self.draw(&qh);
    }

    pub fn clear_highlight(&mut self) {
        if self.highlight.is_none() {
            return;
        }
        self.highlight = None;
        let qh = self.qh.clone();
        self.draw(&qh);
    }

    pub fn set_debug_boxes(&mut self, on: bool, rgb: u32) {
        self.debug_boxes = on;
        self.debug_color = (
            ((rgb >> 16) & 0xFF) as u8,
            ((rgb >> 8) & 0xFF) as u8,
            (rgb & 0xFF) as u8,
        );
        let qh = self.qh.clone();
        self.draw(&qh);
    }

    fn draw(&mut self, _qh: &QueueHandle<Self>) {
        // Attaching a buffer before the compositor has configured the surface
        // is a protocol error that kills the connection. show() and
        // set_regions() arrive back to back, so this is reachable before the
        // first configure has landed; configure() draws once it does.
        if self.layer_surface.is_none() || self.first_configure {
            return;
        }

        let width = self.width;
        let height = self.height;
        let stride = width as i32 * 4;

        // Taken out so `self` is not borrowed while the pool is in use.
        let reusable = if self.buffer_dims == (width, height) { self.buffer.take() } else { None };

        let pool = self.pool.get_or_insert_with(|| {
            SlotPool::new(width as usize * height as usize * 4, &self.shm).expect("failed to create pool")
        });

        // Reuse the previous buffer whenever the compositor has released it;
        // only take a new slot when it is still on screen.
        let buffer = match reusable {
            Some(b) if pool.canvas(&b).is_some() => b,
            _ => {
                let (b, _) = pool
                    .create_buffer(width as i32, height as i32, stride, wl_shm::Format::Argb8888)
                    .expect("failed to create buffer");
                b
            }
        };
        let canvas = pool.canvas(&buffer).expect("buffer canvas");

        // The overlay is invisible at rest. Only the hovered token is ever
        // painted, and these outlines are an opt-in development aid; filling
        // every region would cover the text we are trying to line up against.
        for chunk in canvas.chunks_exact_mut(4) {
            chunk[0] = 0;
            chunk[1] = 0;
            chunk[2] = 0;
            chunk[3] = 0;
        }

        if self.debug_boxes {
            let color = self.debug_color;
            for region in &self.regions {
                let x0 = region.x.max(0);
                let y0 = region.y.max(0);
                let x1 = (region.x + region.width).min(width as i32);
                let y1 = (region.y + region.height).min(height as i32);
                if x1 <= x0 || y1 <= y0 {
                    continue;
                }
                for x in x0..x1 {
                    put_px(canvas, width, x, y0, color);
                    put_px(canvas, width, x, y1 - 1, color);
                }
                for y in y0..y1 {
                    put_px(canvas, width, x0, y, color);
                    put_px(canvas, width, x1 - 1, y, color);
                }
            }
        }

        if let Some((hx, hy, hw, hh, data)) = &self.highlight {
            // Straight copy: the patch is already premultiplied ARGB and
            // already masked to the glyph, so transparent pixels are skipped
            // rather than punching holes in what is underneath.
            for row in 0..*hh {
                let dy = hy + row;
                if dy < 0 || dy >= height as i32 {
                    continue;
                }
                for col in 0..*hw {
                    let dx = hx + col;
                    if dx < 0 || dx >= width as i32 {
                        continue;
                    }
                    let src = ((row * *hw + col) * 4) as usize;
                    if data[src + 3] == 0 {
                        continue;
                    }
                    let dst = (dy as usize * width as usize + dx as usize) * 4;
                    if dst + 3 < canvas.len() {
                        canvas[dst] = data[src];
                        canvas[dst + 1] = data[src + 1];
                        canvas[dst + 2] = data[src + 2];
                        canvas[dst + 3] = data[src + 3];
                    }
                }
            }
        }

        if let Some(layer_surface) = &self.layer_surface {
            layer_surface.wl_surface().damage_buffer(0, 0, width as i32, height as i32);
            buffer.attach_to(layer_surface.wl_surface()).expect("buffer attach");
            layer_surface.wl_surface().commit();
        }
        // Kept for the next draw to reuse once the compositor releases it.
        // Without this every highlight change allocated a fresh screen-sized
        // buffer, since reusable was always None.
        self.buffer = Some(buffer);
        self.buffer_dims = (width, height);
    }

    // --- Region select surface methods ---

    pub fn start_region_select(&mut self) {
        if self.region_select {
            return;
        }
        let qh = self.qh.clone();
        let surface = self.compositor_state.create_surface(&qh);
        let output = self.target_output.clone();
        let layer_surface = self.layer_shell.create_layer_surface(
            &qh,
            surface,
            Layer::Overlay,
            Some("fuwari_select"),
            output.as_ref(),
        );
        layer_surface.set_anchor(Anchor::TOP | Anchor::BOTTOM | Anchor::LEFT | Anchor::RIGHT);
        // Anchored to all four edges, so 0 means "compositor, you tell us".
        // Passing a stale self.width is what let a zero propagate forever.
        layer_surface.set_size(0, 0);
        layer_surface.set_exclusive_zone(-1);
        layer_surface.set_keyboard_interactivity(KeyboardInteractivity::None);
        layer_surface.wl_surface().commit();
        self.select_surface = Some(layer_surface);
        self.first_select_configure = true;
        self.region_select = true;
        self.drag_start = None;
        self.drag_current = self.pointer_pos;
    }

    pub fn stop_region_select(&mut self) {
        self.select_surface = None;
        self.select_pool = None;
        self.region_select = false;
        self.drag_start = None;
        self.first_select_configure = true;
    }

    fn draw_selection(&mut self, qh: &QueueHandle<Self>) {
        let width = self.width;
        let height = self.height;
        let stride = width as i32 * 4;

        let reusable_select = self.select_buffer.take();
        let select_pool = self.select_pool.get_or_insert_with(|| {
            SlotPool::new(width as usize * height as usize * 4 * 2, &self.shm)
                .expect("failed to create select pool")
        });

        // Reuse one buffer; see the note on OverlayState::buffer.
        let buffer = match reusable_select {
            Some(b) if select_pool.canvas(&b).is_some() => b,
            _ => match select_pool
                .create_buffer(width as i32, height as i32, stride, wl_shm::Format::Argb8888)
            {
                Ok((b, _)) => b,
                Err(_) => return, // slot still held; the frame loop retries
            },
        };
        let canvas = match select_pool.canvas(&buffer) {
            Some(c) => c,
            None => return,
        };

        // Dark semi-transparent overlay over the whole screen
        for chunk in canvas.chunks_exact_mut(4) {
            chunk[0] = 0;
            chunk[1] = 0;
            chunk[2] = 0;
            chunk[3] = 128;
        }

        if let Some((sx, sy)) = self.drag_start {
            let (ex, ey) = self.drag_current;
            let x0 = (sx.min(ex) as usize).min(width as usize);
            let y0 = (sy.min(ey) as usize).min(height as usize);
            let x1 = (sx.max(ex) as usize).min(width as usize);
            let y1 = (sy.max(ey) as usize).min(height as usize);

            for y in y0..y1 {
                for x in x0..x1 {
                    let off = y * width as usize * 4 + x * 4;
                    if off + 3 < canvas.len() {
                        canvas[off]     = 0;
                        canvas[off + 1] = 0;
                        canvas[off + 2] = 0;
                        canvas[off + 3] = 0;
                    }
                }
            }

            for t in 0..2usize {
                for x in x0..x1 {
                    let top = (y0 + t).min(height as usize - 1);
                    let off = top * width as usize * 4 + x * 4;
                    if off + 3 < canvas.len() {
                        canvas[off] = 255; canvas[off+1] = 255; canvas[off+2] = 255; canvas[off+3] = 255;
                    }
                    if y1 > t {
                        let bot = y1 - 1 - t;
                        let off = bot * width as usize * 4 + x * 4;
                        if off + 3 < canvas.len() {
                            canvas[off] = 255; canvas[off+1] = 255; canvas[off+2] = 255; canvas[off+3] = 255;
                        }
                    }
                }
                for y in y0..y1 {
                    let left = (x0 + t).min(width as usize - 1);
                    let off = y * width as usize * 4 + left * 4;
                    if off + 3 < canvas.len() {
                        canvas[off] = 255; canvas[off+1] = 255; canvas[off+2] = 255; canvas[off+3] = 255;
                    }
                    if x1 > t {
                        let right = x1 - 1 - t;
                        let off = y * width as usize * 4 + right * 4;
                        if off + 3 < canvas.len() {
                            canvas[off] = 255; canvas[off+1] = 255; canvas[off+2] = 255; canvas[off+3] = 255;
                        }
                    }
                }
            }
        }

        let cx = (self.drag_current.0 as usize).min(width as usize - 1);
        let cy = (self.drag_current.1 as usize).min(height as usize - 1);

        for x in 0..width as usize {
            let off = cy * width as usize * 4 + x * 4;
            if off + 3 < canvas.len() {
                canvas[off] = 255; canvas[off+1] = 255; canvas[off+2] = 255; canvas[off+3] = 200;
            }
        }
        for y in 0..height as usize {
            let off = y * width as usize * 4 + cx * 4;
            if off + 3 < canvas.len() {
                canvas[off] = 255; canvas[off+1] = 255; canvas[off+2] = 255; canvas[off+3] = 200;
            }
        }

        if let Some(select_surface) = &self.select_surface {
            let wl = select_surface.wl_surface();
            // Arm the next frame callback BEFORE committing so the loop continues.
            wl.frame(qh, wl.clone());
            wl.damage_buffer(0, 0, width as i32, height as i32);
            buffer.attach_to(wl).expect("buffer attach");
            wl.commit();
        }
        self.select_buffer = Some(buffer);
    }

    // --- Window drag surface methods ---

    /// `x`/`y` are the window's current top-left in screen coordinates.
    /// `grab_x`/`grab_y` are where inside the window the user pressed, so the
    /// ghost keeps the same grip on the cursor that a real title bar would.
    pub fn start_drag(&mut self, x: i32, y: i32, width: i32, height: i32, grab_x: i32, grab_y: i32) {
        if self.drag_active {
            return;
        }
        let qh = self.qh.clone();
        let surface = self.compositor_state.create_surface(&qh);
        let output = self.target_output.clone();
        let layer_surface = self.layer_shell.create_layer_surface(
            &qh,
            surface,
            Layer::Overlay,
            Some("fuwari_drag"),
            output.as_ref(),
        );
        layer_surface.set_anchor(Anchor::TOP | Anchor::BOTTOM | Anchor::LEFT | Anchor::RIGHT);
        // Anchored to all four edges, so 0 means "compositor, you tell us".
        // Passing a stale self.width is what let a zero propagate forever.
        layer_surface.set_size(0, 0);
        layer_surface.set_exclusive_zone(-1);
        layer_surface.set_keyboard_interactivity(KeyboardInteractivity::None);
        layer_surface.wl_surface().commit();

        self.drag_surface = Some(layer_surface);
        self.first_drag_configure = true;
        self.drag_active = true;
        self.drag_done = false;
        self.drag_size = (width.max(1), height.max(1));
        self.drag_pos = (x, y);
        self.drag_grab = (grab_x, grab_y);
    }

    /// `rgb` is packed 0xRRGGBB. `border` and `radius` are in compositor
    /// logical pixels; `fill_pct` is the interior opacity, 0-100.
    pub fn set_drag_style(&mut self, rgb: u32, border: i32, radius: i32, fill_pct: i32) {
        self.drag_color = (
            ((rgb >> 16) & 0xFF) as u8,
            ((rgb >> 8) & 0xFF) as u8,
            (rgb & 0xFF) as u8,
        );
        self.drag_border = border.max(1) as f32;
        self.drag_radius = radius.max(0) as f32;
        self.drag_fill = fill_pct.clamp(0, 100) as f32 / 100.0;
    }

    pub fn stop_drag(&mut self) {
        self.drag_surface = None;
        self.drag_pool = None;
        self.drag_active = false;
        self.drag_done = false;
        self.first_drag_configure = true;
    }

    fn move_ghost(&mut self, pos: (f64, f64)) {
        if self.drag_done {
            return;
        }
        let (gx, gy) = self.drag_grab;
        let (w, h) = self.drag_size;
        let max_x = (self.width as i32 - w).max(0);
        let max_y = (self.height as i32 - h).max(0);
        let x = (pos.0 as i32 - gx).clamp(0, max_x);
        let y = (pos.1 as i32 - gy).clamp(0, max_y);
        self.drag_pos = (x, y);
    }

    fn finish_drag(&mut self, cancelled: bool) {
        if self.drag_done {
            return;
        }
        self.drag_done = true;
        let msg = if cancelled {
            "cancel".to_string()
        } else {
            format!("{},{}", self.drag_pos.0, self.drag_pos.1)
        };
        if let Some(tx) = &self.evt_tx {
            tx.send(crate::types::Event::DragFinished(msg)).ok();
        }
    }

    fn draw_drag(&mut self, qh: &QueueHandle<Self>) {
        let width = self.width;
        let height = self.height;
        let stride = width as i32 * 4;

        // Copy everything the drawing needs into locals before borrowing the
        // pool, so `canvas` is the only thing holding a borrow.
        let (gx, gy) = self.drag_pos;
        let (gw, gh) = self.drag_size;
        let (cr, cg, cb) = self.drag_color;
        let border = self.drag_border.max(1.0);
        let fill_a = self.drag_fill;
        // a radius larger than half the shorter side would invert the corners
        let radius = self.drag_radius.clamp(0.0, gw.min(gh) as f32 / 2.0);

        let reusable_drag = self.drag_buffer.take();
        let drag_pool = self.drag_pool.get_or_insert_with(|| {
            SlotPool::new(width as usize * height as usize * 4 * 2, &self.shm)
                .expect("failed to create drag pool")
        });

        // Reuse one buffer; this redraws on every pointer motion, so taking a
        // fresh slot each time grows the pool fastest of all three surfaces.
        let buffer = match reusable_drag {
            Some(b) if drag_pool.canvas(&b).is_some() => b,
            _ => match drag_pool
                .create_buffer(width as i32, height as i32, stride, wl_shm::Format::Argb8888)
            {
                Ok((b, _)) => b,
                Err(_) => return, // slot still held; retry on the next frame
            },
        };
        let canvas = match drag_pool.canvas(&buffer) {
            Some(c) => c,
            None => return,
        };

        // Fully transparent base. Unlike region select we do not dim the
        // screen: the user needs to see where they are dropping the window.
        // fill() is a memset, much cheaper than a per-pixel loop.
        canvas.fill(0);

        // A signed distance field for a rounded rectangle. One number per pixel
        // gives us the corners, the border band and the antialiasing at once,
        // instead of four edge loops that cannot round anything.
        let hw = gw as f32 / 2.0;
        let hh = gh as f32 / 2.0;
        let cx = gx as f32 + hw;
        let cy = gy as f32 + hh;

        // Only touch pixels the ghost can cover, plus a pixel of slack for the
        // antialiased edge.
        let pad = 2;
        let x0 = (gx - pad).clamp(0, width as i32) as usize;
        let y0 = (gy - pad).clamp(0, height as i32) as usize;
        let x1 = (gx + gw + pad).clamp(0, width as i32) as usize;
        let y1 = (gy + gh + pad).clamp(0, height as i32) as usize;

        let row = width as usize * 4;
        for py in y0..y1 {
            for px in x0..x1 {
                let dx = (px as f32 + 0.5 - cx).abs() - (hw - radius);
                let dy = (py as f32 + 0.5 - cy).abs() - (hh - radius);
                let ax = dx.max(0.0);
                let ay = dy.max(0.0);
                let d = (ax * ax + ay * ay).sqrt() + dx.max(dy).min(0.0) - radius;

                // coverage of the shape, and of the shape shrunk by the border
                let outer = (0.5 - d).clamp(0.0, 1.0);
                if outer <= 0.0 {
                    continue;
                }
                let inner = (0.5 - (d + border)).clamp(0.0, 1.0);

                // border is opaque, interior is fill_a; the two are disjoint
                let alpha = (outer - inner) + inner * fill_a;
                if alpha <= 0.0 {
                    continue;
                }

                let off = py * row + px * 4;
                if off + 3 >= canvas.len() {
                    continue;
                }
                // wl_shm ARGB8888 expects premultiplied alpha
                canvas[off]     = (cb as f32 * alpha) as u8;
                canvas[off + 1] = (cg as f32 * alpha) as u8;
                canvas[off + 2] = (cr as f32 * alpha) as u8;
                canvas[off + 3] = (alpha * 255.0) as u8;
            }
        }

        if let Some(drag_surface) = &self.drag_surface {
            let wl = drag_surface.wl_surface();
            // Arm the next frame callback BEFORE committing so the loop continues.
            wl.frame(qh, wl.clone());
            wl.damage_buffer(0, 0, width as i32, height as i32);
            buffer.attach_to(wl).expect("buffer attach");
            wl.commit();
        }
        self.drag_buffer = Some(buffer);
    }
}

pub fn new(
    evt_tx: std::sync::mpsc::Sender<crate::types::Event>,
    screen: Arc<crate::event_loop::ScreenSize>,
) -> (OverlayState, wayland_client::EventQueue<OverlayState>, Connection) {
    let conn = Connection::connect_to_env().unwrap();
    let (globals, event_queue) = registry_queue_init::<OverlayState>(&conn).unwrap();
    let qh = event_queue.handle();
    let compositor_state = CompositorState::bind(&globals, &qh).unwrap();
    // Both optional: only freezing needs them.
    let subcompositor =
        SubcompositorState::bind(compositor_state.wl_compositor().clone(), &globals, &qh).ok();
    let viewporter = globals.bind::<WpViewporter, _, _>(&qh, 1..=1, ()).ok();
    let output_state = OutputState::new(&globals, &qh);
    let layer_shell = LayerShell::bind(&globals, &qh).expect("compositor does not support wlr-layer-shell");
    let registry_state = RegistryState::new(&globals);
    let seat_state = SeatState::new(&globals, &qh);
    let shm = Shm::bind(&globals, &qh).expect("wl_shm not available");
    let state = OverlayState {
        registry_state,
        output_state,
        compositor_state,
        layer_shell,
        layer_surface: None,
        first_configure: true,
        pool: None,
        buffer: None,
        buffer_dims: (0, 0),
        frozen: false,
        backdrop: None,
        freeze_over_overlay: false,
        freeze_closing: false,
        frozen_at: Instant::now(),
        freeze_held: false,
        subcompositor,
        viewporter,
        select_surface: None,
        first_select_configure: true,
        select_pool: None,
        select_buffer: None,
        region_select: false,
        drag_start: None,
        drag_current: (0.0, 0.0),
        drag_surface: None,
        first_drag_configure: true,
        drag_pool: None,
        drag_buffer: None,
        drag_active: false,
        drag_done: false,
        drag_size: (0, 0),
        drag_pos: (0, 0),
        drag_grab: (0, 0),
        drag_color: (255, 255, 255),
        drag_border: 2.0,
        drag_radius: 0.0,
        drag_fill: 0.0,
        seat_state,
        pointer: None,
        pointer_pos: (0.0, 0.0),
        evt_tx: Some(evt_tx),
        regions: Vec::new(),
        hovered: None,
        highlight: None,
        debug_boxes: false,
        debug_color: (0, 255, 0),
        shm,
        // No hardcoded fallback: these were the developer's own screen
        // dimensions, which silently produced plausible-but-wrong geometry on
        // every other machine. 0 means "unknown"; anchored surfaces pass 0 to
        // set_size so the compositor tells us the real value instead.
        width: 0,
        height: 0,
        screen,
        target_output_name: None,
        target_output: None,
        qh: qh.clone(),
        exit: false,
    };
    (state, event_queue, conn)
}

/// ARGB8888 little-endian: bytes are B, G, R, A.
fn put_px(canvas: &mut [u8], width: u32, x: i32, y: i32, rgb: (u8, u8, u8)) {
    if x < 0 || y < 0 || x >= width as i32 {
        return;
    }
    let off = (y as usize * width as usize + x as usize) * 4;
    if off + 3 < canvas.len() {
        canvas[off] = rgb.2;
        canvas[off + 1] = rgb.1;
        canvas[off + 2] = rgb.0;
        canvas[off + 3] = 255;
    }
}
