//! Project links: the Help menu, the About dialog, the start screen and the title bar all open
//! these. RulZ Photocraft is speedyrulz's fork, so they lead to its repository.

use serde_json::{Value, json};

use crate::PhotocraftApp;

pub const GITHUB: &str = "https://github.com/speedyrulz/rulz-photocraft";
pub const ISSUES: &str = "https://github.com/speedyrulz/rulz-photocraft/issues";
/// The user guide, which stands in for upstream's tutorials page (Convert Tool Presets' link).
pub const TUTORIALS: &str = "https://github.com/speedyrulz/rulz-photocraft/tree/main/docs/user";
/// The user guide page about painting on a Smart Object (`docs/user/guides/paint-on-a-smart-object.md`), which the
/// Classic gradient's Smart Object alert opens with Learn More (#12584).
pub const SMART_OBJECT_HELP: &str = "https://github.com/speedyrulz/rulz-photocraft/blob/main/docs/user/guides/paint-on-a-smart-object.md";

/// Help-menu link commands: (id, url). Labels live in `menus::UI_COMMANDS`.
pub const COMMANDS: &[(&str, &str)] = &[("help.github", GITHUB), ("help.reportIssue", ISSUES)];

pub fn url_for(id: &str) -> Option<&'static str> {
    static URLS: std::sync::OnceLock<std::collections::HashMap<&'static str, &'static str>> = std::sync::OnceLock::new();
    URLS.get_or_init(|| {
        let mut urls = std::collections::HashMap::new();
        for &(id, url) in COMMANDS {
            urls.entry(id).or_insert(url);
        }
        urls
    })
    .get(id)
    .copied()
}

/// Open `url` in the system browser (a new tab on the web) and note it in the status bar. Prefers
/// the platform `open_url` service (reliable on Windows/macOS/Linux); falls back to `ctx.open_url`.
pub fn open(app: &mut PhotocraftApp, ctx: &egui::Context, url: &str) -> Value {
    let opened = app.services.open_url.as_ref().map(|f| f(url).is_ok()).unwrap_or(false);
    if !opened {
        ctx.open_url(egui::OpenUrl::new_tab(url));
    }
    let template = "Opened {url}";
    app.ui.status = crate::i18n::fmt(tl!(template), &[("url", url)]);
    json!({"url": url})
}

/// Open a saved local file through the platform `open_url` service (no-op when unset, as on
/// the web), reporting a failure in the status bar without failing the save.
pub fn open_file(app: &mut PhotocraftApp, path: &str) {
    let Some(open_url) = app.services.open_url.as_ref() else { return };
    if let Err(e) = open_url(path) {
        app.ui.status = e;
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn links_open_through_the_platform_service() {
        // Issue #14: links (Help menu, About, start-page links) must open in the browser.
        // They route through the `open_url` service rather than the unreliable `ctx.open_url`.
        use std::sync::{Arc, Mutex};
        let opened: Arc<Mutex<Vec<String>>> = Arc::new(Mutex::new(Vec::new()));
        let rec = opened.clone();
        let services = crate::Services {
            open_url: Some(Box::new(move |u: &str| {
                rec.lock().unwrap().push(u.to_string());
                Ok(())
            })),
            ..Default::default()
        };
        let mut app = PhotocraftApp::new(photocraft_engine::Session::new(), services);
        let ctx = app.ctx().clone();
        // Every Help-menu link id reaches the service with its URL.
        for (id, url) in COMMANDS {
            crate::menus::invoke(&mut app, &ctx, id, json!({})).unwrap();
            assert_eq!(opened.lock().unwrap().last().map(String::as_str), Some(*url), "{id}");
        }
        // The direct open() helper (About / start-page links) also uses it.
        open(&mut app, &ctx, GITHUB);
        assert_eq!(opened.lock().unwrap().last().map(String::as_str), Some(GITHUB));
    }
}
