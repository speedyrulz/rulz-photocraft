//! AI › AI Upscale…: a form over the engine's `ai.upscale`, which sends the image through the
//! bundled ComfyUI workflow, hosted on the framework's dialog host.
//!
//! What most runs change is in front: where ComfyUI is, the output size, the seed and the models.
//! Everything else the workflow offers ([`workflow::OPTIONS`]) waits under Advanced, in groups, so
//! the table of options decides what's here. Fields are the command's parameters, so automation
//! can read and set them (`ui.dialog.set`); `__status`, `__choices` and `__missing` hold what the
//! server said.
//!
//! Opening the dialog asks the server what it has, on a worker so a server that doesn't answer
//! can't hold up a frame. The lists fill in when it answers, and without an answer the dialog still
//! works with the workflow's own values. The choices are remembered across runs (`prefs.dialogs`).

use std::sync::{Arc, Mutex, PoisonError};

use craft::ui::contract::{Bind, Entry, Outcome as _, Show as _};
use craft::ui::dialog::{DialogId, DialogResult, DialogStack, StackDialog, dialog_id};
use craft::ui::patterns::form_dialogs::FormDialog;
use craft::ui::pickers::Select;
use craft::ui::runtime::env::Label;
use egui::{FontId, RichText};
use photocraft_comfy::workflow::{self, Kind, Opt, Section, Size};
use photocraft_engine::ai_cmds::UPSCALE as COMMAND;
use serde_json::{Map, Value, json};

use crate::PhotocraftApp;
use crate::theme::Tokens;

const URL: &str = "url";
const RANDOMIZE: &str = "randomizeSeed";
const LABEL_W: f32 = 118.0;
const FIELD_W: f32 = 400.0;
const ADVANCED_H: f32 = 300.0;

fn label_of(text: &str) -> Label {
    Label::from(text.to_string())
}

/// The AI Upscale dialog: the command's parameters and what the server said, in one map.
pub struct AiUpscaleDialog {
    fields: Map<String, Value>,
}

impl StackDialog for AiUpscaleDialog {
    type Result = Map<String, Value>;

    fn id(&self) -> DialogId {
        dialog_id("rulz.aiUpscale")
    }

    fn key(&self) -> Option<&str> {
        Some(COMMAND)
    }

    fn show(&mut self, ui: &mut egui::Ui, _stack: &DialogStack) -> Option<DialogResult<Map<String, Value>>> {
        let shown = FormDialog::new(label_of(tl!("AI Upscale")), Bind::bound(&mut self.fields)).ok_label(label_of(tl!("Upscale"))).show(ui, |ui, _form, f| {
            body(ui, f);
            true
        });
        match (shown.accepted, shown.closed) {
            (Some(fields), _) => Some(DialogResult::Ok(fields)),
            (None, Some(_)) => Some(DialogResult::Cancel),
            (None, None) => None,
        }
    }

    fn confirm(&mut self, _ctx: &egui::Context) -> Option<Map<String, Value>> {
        Some(self.fields.clone())
    }

    fn json_fields(&self) -> Option<Value> {
        let mut f = self.fields.clone();
        f.insert("__command".into(), json!(COMMAND));
        Some(Value::Object(f))
    }

    fn set_json_field(&mut self, ctx: &egui::Context, field: &str, value: Value) -> Result<(), String> {
        if field.starts_with("__") || !self.fields.contains_key(field) {
            return Err(format!("the AI Upscale dialog has no field `{field}`"));
        }
        self.fields.insert(field.into(), value);
        ctx.request_repaint();
        Ok(())
    }
}

/// The dialog for a parameterless `ai.upscale`; a call with params runs without one.
pub fn menu(app: &mut PhotocraftApp, id: &str, params: &Value) -> Option<Result<Value, String>> {
    if id != COMMAND || params.as_object().is_some_and(|m| m.keys().any(|k| !k.starts_with("__"))) {
        return None;
    }
    if let Err(e) = photocraft_engine::commands::find(COMMAND).map_or(Ok(()), |spec| (spec.enabled)(&app.session)) {
        return Some(Err(e.to_string()));
    }
    Some(Ok(json!({ "dialog": open(app).value().to_string() })))
}

/// The defaults under what was chosen last time.
fn starting_values(app: &PhotocraftApp) -> Map<String, Value> {
    let mut f = workflow::defaults();
    f.insert(URL.into(), json!(photocraft_comfy::DEFAULT_URL));
    f.insert(RANDOMIZE.into(), json!(true));
    if let Some(Value::Object(saved)) = app.session.prefs().dialogs.get(COMMAND) {
        for (key, value) in saved {
            // Settings from a version with other options drop out.
            if f.contains_key(key) {
                f.insert(key.clone(), value.clone());
            }
        }
    }
    f
}

/// The fields a new dialog starts with: the remembered values and the active document's size.
fn opening_fields(app: &PhotocraftApp) -> Map<String, Value> {
    let mut f = starting_values(app);
    let size = app.session.active().map(|st| (st.doc.size.width, st.doc.size.height)).unwrap_or((0, 0));
    f.insert("__width".into(), json!(size.0));
    f.insert("__height".into(), json!(size.1));
    f
}

pub fn open(app: &mut PhotocraftApp) -> DialogId {
    let fields = opening_fields(app);
    app.framework.dialogs.open(AiUpscaleDialog { fields })
}

/// The workflow's own values. The server stays, and so does what it listed.
#[cfg(test)]
fn reset(f: &mut Map<String, Value>) {
    let url = f.get(URL).cloned();
    f.retain(|k, _| k.starts_with("__"));
    f.extend(workflow::defaults());
    f.insert(URL.into(), url.unwrap_or(json!(photocraft_comfy::DEFAULT_URL)));
    f.insert(RANDOMIZE.into(), json!(true));
}

/// The command's parameters: the dialog's fields without its own.
fn params(f: &Map<String, Value>) -> Map<String, Value> {
    f.iter().filter(|(k, _)| !k.starts_with("__") && k.as_str() != RANDOMIZE).map(|(k, v)| (k.clone(), v.clone())).collect()
}

/// OK: runs the command with the dialog's values and remembers them once it started.
pub fn confirm(app: &mut PhotocraftApp, f: &Map<String, Value>) -> Result<Value, String> {
    let mut f = f.clone();
    if f.get(RANDOMIZE).and_then(Value::as_bool).unwrap_or(false) {
        f.insert("seed".into(), json!(new_seed()));
    }
    let result = app.run(COMMAND, Value::Object(params(&f)));
    if result.is_ok() {
        // With the seed this run used, so a good result can be repeated.
        let mut remembered = params(&f);
        remembered.insert(RANDOMIZE.into(), f.get(RANDOMIZE).cloned().unwrap_or(json!(false)));
        app.session.edit_prefs(|p| {
            p.dialogs.insert(COMMAND.into(), Value::Object(remembered));
        });
    }
    result
}

/// The dialog's result pump (a `TAKERS` row): OK runs the upscale; Cancel runs nothing.
pub(crate) fn take(app: &mut PhotocraftApp, _ctx: &egui::Context) {
    if let Some(DialogResult::Ok(fields)) = app.framework.dialogs.take::<AiUpscaleDialog>()
        && let Err(error) = confirm(app, &fields)
    {
        app.ui.status = error;
        app.ui.status_error = true;
    }
}

#[cfg(not(target_arch = "wasm32"))]
fn new_seed() -> u64 {
    photocraft_comfy::client::random_seed()
}

#[cfg(target_arch = "wasm32")]
fn new_seed() -> u64 {
    0
}

/// A probe's answer, filled in by its worker.
type Slot = Arc<Mutex<Option<Value>>>;

fn slot_id() -> egui::Id {
    egui::Id::unique("ai-upscale-probe")
}

/// Ask the server at the `url` field what it has. Replaces a probe still running: a late answer
/// for the old address lands in a slot nobody reads.
#[cfg(not(target_arch = "wasm32"))]
fn start_probe(ctx: &egui::Context, f: &mut Map<String, Value>) {
    let url = text(f, URL);
    let slot: Slot = Arc::new(Mutex::new(None));
    let (done, repaint) = (slot.clone(), ctx.clone());
    let spawned = std::thread::Builder::new().name("comfy-probe".into()).spawn(move || {
        let answer = photocraft_comfy::client::Client::new(&url).and_then(|c| c.probe());
        let answer = match answer {
            Ok(info) => json!({"version": info.version, "choices": info.choices, "missing": info.missing}),
            Err(e) => json!({"error": e.to_string()}),
        };
        *done.lock().unwrap_or_else(PoisonError::into_inner) = Some(answer);
        repaint.request_repaint();
    });
    match spawned {
        Ok(_) => {
            ctx.data_mut(|d| d.insert_temp(slot_id(), slot));
            f.insert("__probing".into(), json!(true));
            f.insert("__status".into(), json!(tl!("Connecting…")));
            f.remove("__ok");
        }
        Err(e) => {
            f.insert("__status".into(), json!(e.to_string()));
            f.insert("__ok".into(), json!(false));
        }
    }
}

#[cfg(target_arch = "wasm32")]
fn start_probe(_: &egui::Context, f: &mut Map<String, Value>) {
    f.insert("__status".into(), json!(tl!("AI commands need the desktop app")));
    f.insert("__ok".into(), json!(false));
}

/// Take in a probe's answer when it has come.
fn finish_probe(ctx: &egui::Context, f: &mut Map<String, Value>) {
    if !f.contains_key("__probing") {
        return;
    }
    let slot: Option<Slot> = ctx.data(|d| d.get_temp(slot_id()));
    let answer = slot.and_then(|s| s.lock().unwrap_or_else(PoisonError::into_inner).take());
    let Some(answer) = answer else { return };
    f.remove("__probing");
    if let Some(error) = answer.get("error").and_then(Value::as_str) {
        f.insert("__status".into(), json!(error));
        f.insert("__ok".into(), json!(false));
        f.remove("__choices");
        f.remove("__missing");
        return;
    }
    let version = answer.get("version").and_then(Value::as_str).unwrap_or("");
    let template = "Connected to ComfyUI {version}";
    f.insert("__status".into(), json!(crate::i18n::fmt(tl!(template), &[("version", version)])));
    f.insert("__ok".into(), json!(true));
    f.insert("__choices".into(), answer.get("choices").cloned().unwrap_or(json!({})));
    f.insert("__missing".into(), answer.get("missing").cloned().unwrap_or(json!([])));
}

fn text(f: &Map<String, Value>, key: &str) -> String {
    f.get(key).and_then(Value::as_str).unwrap_or_default().to_string()
}

fn number(f: &Map<String, Value>, key: &str) -> f64 {
    f.get(key).and_then(Value::as_f64).unwrap_or(0.0)
}

/// A row's label, right-aligned in the label column; a long translation is cut, never run into the field.
fn label(ui: &mut egui::Ui, text: &str) {
    let t = Tokens::get(ui.ctx());
    ui.allocate_ui_with_layout(egui::vec2(LABEL_W, 22.0), egui::Layout::right_to_left(egui::Align::Center), |ui| {
        ui.add(egui::Label::new(RichText::new(text).font(FontId::proportional(12.0)).color(t.text_dim)).truncate());
    });
}

/// Indents a row past the label column.
fn indent(ui: &mut egui::Ui) {
    ui.add_space(LABEL_W + ui.spacing().item_spacing.x);
}

fn tip(response: egui::Response, o: &Opt) -> egui::Response {
    if o.tip.is_empty() { response } else { response.on_hover_text(tl!(o.tip)) }
}

/// A section's heading and rule.
fn section(ui: &mut egui::Ui, title: &str) {
    let t = Tokens::get(ui.ctx());
    ui.label(RichText::new(title).font(FontId::proportional(12.0)).color(t.text).strong());
    ui.separator();
}

/// What the server lists for option `key`, with the current value first when it isn't listed.
fn choices(f: &Map<String, Value>, key: &str, current: &str) -> Vec<String> {
    let listed = f.get("__choices").and_then(|c| c.get(key)).and_then(Value::as_array);
    let mut list: Vec<String> = listed.map(|l| l.iter().filter_map(Value::as_str).map(str::to_string).collect()).unwrap_or_default();
    if !list.iter().any(|c| c == current) {
        list.insert(0, current.to_string());
    }
    list
}

/// Choices set to something the connected server doesn't list.
fn absent_choices(f: &Map<String, Value>) -> Vec<String> {
    let Some(listed) = f.get("__choices").and_then(Value::as_object) else { return Vec::new() };
    let absent = |o: &&Opt| {
        o.kind == Kind::Choice
            && listed.get(o.key).and_then(Value::as_array).is_some_and(|l| !l.iter().any(|c| c.as_str() == f.get(o.key).and_then(Value::as_str)))
    };
    workflow::OPTIONS.iter().filter(absent).map(|o| text(f, o.key)).collect()
}

/// A value as the field shows it: three decimals are all any option uses.
fn tidy(value: f64) -> f64 {
    (value * 1000.0).round() / 1000.0
}

/// A whole-number field; `i64` so seeds past `f32`'s exact range keep every digit, and -1 ("no
/// limit") stays.
fn int_field(ui: &mut egui::Ui, f: &mut Map<String, Value>, key: &str, min: i64, max: i64, width: f32) -> egui::Response {
    let max = max.max(min);
    let mut value = f.get(key).and_then(Value::as_i64).unwrap_or(min).clamp(min, max);
    let response = ui.add_sized([width, 22.0], egui::DragValue::new(&mut value).range(min..=max).speed(1.0));
    if response.changed() {
        f.insert(key.into(), json!(value));
    }
    response
}

/// A number field over `min..=max`, with an optional unit after it.
fn float_field(ui: &mut egui::Ui, f: &mut Map<String, Value>, key: &str, min: f64, max: f64, suffix: &str) -> egui::Response {
    let mut value = number(f, key).clamp(min, max);
    let response = ui.add_sized([84.0, 22.0], egui::DragValue::new(&mut value).range(min..=max).speed(0.01).max_decimals(3).suffix(suffix));
    if response.changed() {
        f.insert(key.into(), json!(tidy(value)));
    }
    response
}

/// One option's row: its label and the editor its kind calls for.
fn option_row(ui: &mut egui::Ui, f: &mut Map<String, Value>, o: &Opt) {
    if o.kind == Kind::Bool {
        ui.horizontal(|ui| {
            indent(ui);
            let mut on = f.get(o.key).and_then(Value::as_bool).unwrap_or(false);
            if tip(ui.checkbox(&mut on, tl!(o.label)), o).changed() {
                f.insert(o.key.into(), json!(on));
            }
        });
        return;
    }
    ui.horizontal(|ui| {
        label(ui, tl!(o.label));
        // Advanced's rows are indented: they fit the column that's left.
        let width = ui.available_width().min(FIELD_W);
        match o.kind {
            Kind::Choice => {
                let current = text(f, o.key);
                let entries: Vec<Entry<String>> = choices(f, o.key, &current).into_iter().map(|c| Entry::new(c.clone(), label_of(&c))).collect();
                ui.allocate_ui(egui::vec2(width, 22.0), |ui| {
                    let out = Select::new(label_of(tl!(o.label)), Bind::given(current.clone()), &entries).show(ui);
                    if let Some(picked) = out.value().filter(|p| **p != current).cloned() {
                        f.insert(o.key.into(), json!(picked));
                    }
                });
            }
            Kind::Int { min, max } => {
                tip(int_field(ui, f, o.key, min, max, if max > 1 << 24 { 180.0 } else { 84.0 }), o);
            }
            Kind::Float { min, max } => {
                tip(float_field(ui, f, o.key, min, max, ""), o);
            }
            Kind::Text => {
                let mut value = text(f, o.key);
                if tip(ui.add(egui::TextEdit::singleline(&mut value).desired_width(width)), o).changed() {
                    f.insert(o.key.into(), json!(value));
                }
            }
            Kind::Multiline => {
                let mut value = text(f, o.key);
                if tip(ui.add(egui::TextEdit::multiline(&mut value).desired_width(width).desired_rows(3)), o).changed() {
                    f.insert(o.key.into(), json!(value));
                }
            }
            Kind::Bool => {}
        }
    });
}

/// A note under the fields, wrapped to the field column.
fn note(ui: &mut egui::Ui, text: String, color: egui::Color32) {
    ui.horizontal(|ui| {
        indent(ui);
        ui.set_max_width(FIELD_W);
        ui.add(egui::Label::new(RichText::new(text).font(FontId::proportional(11.5)).color(color)).wrap());
    });
}

fn server_rows(ui: &mut egui::Ui, f: &mut Map<String, Value>) {
    let t = Tokens::get(ui.ctx());
    let mut connect = false;
    ui.horizontal(|ui| {
        label(ui, tl!("ComfyUI address:"));
        let mut url = text(f, URL);
        let response = ui.add(egui::TextEdit::singleline(&mut url).hint_text(photocraft_comfy::DEFAULT_URL).desired_width(FIELD_W - 92.0));
        if response.changed() {
            f.insert(URL.into(), json!(url));
            f.insert("__urlEdited".into(), json!(true));
        }
        if response.lost_focus() && f.remove("__urlEdited").is_some() {
            connect = true;
        }
        let probing = f.contains_key("__probing");
        connect |= ui.add_enabled(!probing, egui::Button::new(tl!("Connect")).min_size(egui::vec2(84.0, 22.0))).clicked();
    });
    if connect {
        start_probe(ui.ctx(), f);
    }
    let color = match f.get("__ok").and_then(Value::as_bool) {
        Some(true) => t.text_dim,
        Some(false) => t.danger,
        None => t.text_faint,
    };
    note(ui, text(f, "__status"), color);
    let missing: Vec<String> =
        f.get("__missing").and_then(Value::as_array).map(|l| l.iter().filter_map(Value::as_str).map(str::to_string).collect()).unwrap_or_default();
    let absent = absent_choices(f);
    if !missing.is_empty() {
        let template = "This server lacks nodes the workflow needs: {nodes}";
        note(ui, crate::i18n::fmt(tl!(template), &[("nodes", missing.join(", ").as_str())]), t.danger);
    } else if !absent.is_empty() {
        let template = "Not on this server: {names}";
        note(ui, crate::i18n::fmt(tl!(template), &[("names", absent.join(", ").as_str())]), t.danger);
    }
}

fn output_rows(ui: &mut egui::Ui, f: &mut Map<String, Value>) {
    let t = Tokens::get(ui.ctx());
    section(ui, tl!("Output"));
    ui.horizontal(|ui| {
        label(ui, tl!("Size:"));
        let mode = if text(f, "sizeMode") == "scale" { "scale".to_string() } else { "megapixels".to_string() };
        let modes = [Entry::new("megapixels".to_string(), label_of(tl!("Megapixels"))), Entry::new("scale".to_string(), label_of(tl!("Multiple of source")))];
        let mut picked = mode.clone();
        ui.allocate_ui(egui::vec2(150.0, 22.0), |ui| {
            if let Some(value) = Select::new(label_of(tl!("Size")), Bind::given(mode.clone()), &modes).show(ui).value().cloned() {
                picked = value;
            }
        });
        if picked != mode {
            f.insert("sizeMode".into(), json!(picked));
        }
        if picked == "scale" {
            float_field(ui, f, "scale", 0.01, workflow::MAX_SCALE, "×");
        } else {
            float_field(ui, f, "megapixels", 0.01, workflow::MAX_MEGAPIXELS, " MP");
        }
    });
    let (width, height) = (number(f, "__width") as u32, number(f, "__height") as u32);
    if let Ok(size) = Size::from_params(f) {
        let (w, h) = size.output(width, height, number(f, "divisibleBy").clamp(0.0, 512.0) as u32);
        let template = "{source} source → {output} px";
        let line = crate::i18n::fmt(tl!(template), &[("source", format!("{width} × {height}").as_str()), ("output", format!("{w} × {h}").as_str())]);
        note(ui, line, t.text_dim);
    }
    ui.horizontal(|ui| {
        label(ui, tl!("Seed:"));
        let mut randomize = f.get(RANDOMIZE).and_then(Value::as_bool).unwrap_or(false);
        ui.add_enabled_ui(!randomize, |ui| int_field(ui, f, "seed", 0, i64::try_from(workflow::MAX_SEED).unwrap_or(i64::MAX), 160.0));
        if ui.checkbox(&mut randomize, tl!("New seed each run")).changed() {
            f.insert(RANDOMIZE.into(), json!(randomize));
        }
    });
}

fn advanced_rows(ui: &mut egui::Ui, f: &mut Map<String, Value>) {
    egui::CollapsingHeader::new(tl!("Advanced")).id_salt("ai-upscale-advanced").default_open(false).show(ui, |ui| {
        egui::ScrollArea::vertical().id_salt("ai-upscale-advanced-scroll").max_height(ADVANCED_H).auto_shrink([false, true]).show(ui, |ui| {
            ui.spacing_mut().item_spacing.y = 6.0;
            for section in Section::ADVANCED {
                egui::CollapsingHeader::new(tl!(section.label())).id_salt(("ai-upscale-section", section.label())).default_open(false).show(ui, |ui| {
                    for o in workflow::OPTIONS.iter().filter(|o| o.section == section) {
                        option_row(ui, f, o);
                    }
                });
            }
        });
    });
}

fn body(ui: &mut egui::Ui, f: &mut Map<String, Value>) {
    ui.spacing_mut().item_spacing.y = 6.0;
    ui.set_width(LABEL_W + FIELD_W + 12.0);
    finish_probe(ui.ctx(), f);
    if !f.contains_key("__status") {
        start_probe(ui.ctx(), f);
    }
    server_rows(ui, f);
    ui.add_space(4.0);
    output_rows(ui, f);
    ui.add_space(4.0);
    section(ui, tl!(Section::Models.label()));
    for o in workflow::OPTIONS.iter().filter(|o| o.section == Section::Models) {
        option_row(ui, f, o);
    }
    ui.add_space(4.0);
    advanced_rows(ui, f);
}

#[cfg(test)]
mod tests {
    use super::*;

    fn app() -> Box<PhotocraftApp> {
        let mut app = PhotocraftApp::new(photocraft_engine::Session::new(), crate::Services::default());
        app.session.execute("file.new", json!({"width": 1000, "height": 500})).unwrap();
        app
    }

    fn fields(app: &PhotocraftApp) -> Map<String, Value> {
        app.framework.dialogs.get::<AiUpscaleDialog>().unwrap().fields.clone()
    }

    #[test]
    fn the_menu_item_opens_the_dialog_on_the_workflow_s_values() {
        let mut app = app();
        let ctx = app.ctx().clone();
        let r = crate::menus::invoke(&mut app, &ctx, COMMAND, json!({})).unwrap();
        assert!(r["dialog"].is_string());
        let f = fields(&app);
        assert_eq!(f[URL], photocraft_comfy::DEFAULT_URL);
        assert_eq!(f["megapixels"], 4);
        assert_eq!(f["steps"], 8);
        assert_eq!((f["__width"].as_u64(), f["__height"].as_u64()), (Some(1000), Some(500)));
        assert!(!app.session.prefs().dialogs.contains_key(COMMAND), "opening remembers nothing");
    }

    #[test]
    fn only_the_command_s_params_are_sent() {
        let mut f = workflow::defaults();
        f.insert(URL.into(), json!("x"));
        f.insert(RANDOMIZE.into(), json!(true));
        f.insert("__choices".into(), json!({}));
        let p = params(&f);
        assert!(p.contains_key(URL) && p.contains_key("seed"));
        assert!(!p.keys().any(|k| k.starts_with("__") || k == RANDOMIZE));
    }

    #[test]
    fn a_failed_run_remembers_nothing_and_says_why() {
        let mut app = app();
        // A port nothing listens on: the run fails, whether inline or as a job.
        let port = std::net::TcpListener::bind("127.0.0.1:0").unwrap().local_addr().unwrap().port();
        let mut f = opening_fields(&app);
        f.insert(URL.into(), json!(format!("http://127.0.0.1:{port}")));
        let e = confirm(&mut app, &f).unwrap_err();
        assert!(e.contains("Could not reach ComfyUI"), "{e}");
        assert!(!app.session.prefs().dialogs.contains_key(COMMAND));
    }

    #[test]
    fn remembered_values_come_back_and_unknown_ones_drop_out() {
        let mut app = app();
        let mut f = opening_fields(&app);
        f.insert(URL.into(), json!("not a url at all"));
        // Bad address: nothing runs, nothing is remembered, and the value isn't lost to a panic.
        assert!(confirm(&mut app, &f).is_err());

        let mut saved = workflow::defaults();
        saved.insert("seed".into(), json!(1234));
        saved.insert("steps".into(), json!(12));
        saved.insert(RANDOMIZE.into(), json!(false));
        saved.insert("fromAnOldVersion".into(), json!(1));
        app.session.edit_prefs(|p| {
            p.dialogs.insert(COMMAND.into(), Value::Object(saved));
        });
        let f = opening_fields(&app);
        assert_eq!((&f["seed"], &f["steps"], &f[RANDOMIZE]), (&json!(1234), &json!(12), &json!(false)));
        assert!(!f.contains_key("fromAnOldVersion"));
    }

    #[test]
    fn automation_sets_known_fields_only() {
        let mut app = app();
        open(&mut app);
        let ctx = app.ctx().clone();
        let dialog = app.framework.dialogs.get_mut::<AiUpscaleDialog>().unwrap();
        assert!(dialog.set_json_field(&ctx, "steps", json!(20)).is_ok());
        assert!(dialog.set_json_field(&ctx, "nope", json!(1)).is_err());
        assert!(dialog.set_json_field(&ctx, "__status", json!("x")).is_err());
        assert_eq!(dialog.json_fields().unwrap()["steps"], 20);
    }

    #[test]
    fn reset_restores_the_workflow_but_keeps_the_server() {
        let mut f = workflow::defaults();
        f.insert(URL.into(), json!("http://gpu:8188"));
        f.insert("steps".into(), json!(99));
        f.insert("__choices".into(), json!({"unet": ["a"]}));
        reset(&mut f);
        assert_eq!(f["steps"], 8);
        assert_eq!(f[URL], "http://gpu:8188");
        assert_eq!(f["__choices"], json!({"unet": ["a"]}));
    }

    #[test]
    fn choices_keep_the_current_value_and_flag_what_the_server_lacks() {
        let mut f = workflow::defaults();
        f.insert("__choices".into(), json!({"unet": ["a.safetensors"], "vae": [f["vae"].clone()]}));
        assert_eq!(choices(&f, "unet", "a.safetensors"), ["a.safetensors"]);
        assert_eq!(choices(&f, "unet", "other"), ["other", "a.safetensors"]);
        assert_eq!(choices(&f, "lora", "only"), ["only"], "no list yet");
        assert_eq!(absent_choices(&f), [text(&f, "unet")]);
        f.insert("unet".into(), json!("a.safetensors"));
        assert!(absent_choices(&f).is_empty());
    }

    #[test]
    fn a_probe_s_answer_fills_the_lists_and_an_error_says_why() {
        let ctx = egui::Context::default();
        let answer = |value: Value, f: &mut Map<String, Value>| {
            let slot: Slot = Arc::new(Mutex::new(Some(value)));
            ctx.data_mut(|d| d.insert_temp(slot_id(), slot));
            f.insert("__probing".into(), json!(true));
            finish_probe(&ctx, f);
        };
        let mut f = Map::new();
        answer(json!({"version": "0.42.0", "choices": {"unet": ["a"]}, "missing": ["X"]}), &mut f);
        assert_eq!(f["__status"], "Connected to ComfyUI 0.42.0");
        assert_eq!(f["__ok"], true);
        assert_eq!(f["__choices"], json!({"unet": ["a"]}));
        assert_eq!(f["__missing"], json!(["X"]));
        assert!(!f.contains_key("__probing"));
        answer(json!({"error": "down"}), &mut f);
        assert_eq!(f["__status"], "down");
        assert_eq!(f["__ok"], false);
        assert!(!f.contains_key("__choices"));
    }

    #[test]
    fn the_dialog_is_gated_by_the_engine_without_a_document() {
        let mut app = PhotocraftApp::new(photocraft_engine::Session::new(), crate::Services::default());
        assert!((photocraft_engine::commands::find(COMMAND).unwrap().enabled)(&app.session).is_err());
        assert!(app.run(COMMAND, json!({"url": "http://127.0.0.1:9"})).is_err());
        let ctx = app.ctx().clone();
        assert!(crate::menus::invoke(&mut app, &ctx, COMMAND, json!({})).is_err(), "no dialog without a document");
    }
}
