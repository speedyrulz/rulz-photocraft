//! The RulZ brand: the app icon (`assets/app-icon/`, see its README) at the left of the title bar,
//! where Photoshop shows its "Ps" tile, and the bare "R" mark (`assets/rulz/`) on the Home screen
//! and in About. The PNGs carry their own transparency. The title bar's framework `Picture` stores
//! the decoded icon once; the "R" is decoded once per context into a mipmapped texture, so it stays
//! crisp at any size and display scale.

use std::sync::Arc;

use craft::ui::display::Picture;
use egui::{Color32, Context, Id, Rect, TextureHandle, Ui, pos2};
use photocraft_codecs::{ChannelLayout, SampleType};

/// 128 px: sharp at 20 pt on a 3× display.
const ICON_PNG: &[u8] = include_bytes!("../../../../assets/app-icon/hicolor/128x128/apps/ai.storyteller.photocraft.png");
/// The "R" with a white lower stroke, for dark themes.
const MARK_PNG: &[u8] = include_bytes!("../../../../assets/rulz/mark.png");
/// The "R" in its original red and black, for light themes.
const MARK_LIGHT_PNG: &[u8] = include_bytes!("../../../../assets/rulz/mark-light.png");

/// The key the picture store keeps the decoded icon under.
const KEY: u64 = 0x7068_6f74_6f63_7266;

/// A PNG's pixels (one transparent pixel if it couldn't be decoded, which a test rules out).
fn decode_png(png: &[u8]) -> egui::ColorImage {
    let rgba = photocraft_codecs::decode(png).ok().map(|img| img.convert(ChannelLayout::Rgba, SampleType::U8));
    match rgba {
        Some(img) if img.data().len() == img.width() as usize * img.height() as usize * 4 => {
            egui::ColorImage::from_rgba_unmultiplied([img.width() as usize, img.height() as usize], img.data())
        }
        _ => egui::ColorImage::filled([1, 1], Color32::TRANSPARENT),
    }
}

/// The app icon's pixels.
fn decode() -> egui::ColorImage {
    decode_png(ICON_PNG)
}

/// The brand mark as a decorative picture: the empty label keeps a screen reader from announcing it.
pub(crate) fn mark() -> Picture<'static> {
    Picture::new("", KEY, &decode)
}

/// The "R" in the variant for a dark or a light theme.
fn logo_png(dark: bool) -> (&'static str, &'static [u8]) {
    if dark { ("rulz-brand-logo", MARK_PNG) } else { ("rulz-brand-logo-light", MARK_LIGHT_PNG) }
}

/// The "R" as an image, for About's header.
pub(crate) fn logo_image(dark: bool) -> Arc<egui::ColorImage> {
    Arc::new(decode_png(logo_png(dark).1))
}

/// The "R" texture, uploaded on first use and kept in the context.
fn texture(ctx: &Context, name: &'static str, png: &[u8]) -> TextureHandle {
    let id = Id::unique(name);
    if let Some(tex) = ctx.data(|d| d.get_temp::<TextureHandle>(id)) {
        return tex;
    }
    let options = egui::TextureOptions { mipmap_mode: Some(egui::TextureFilter::Linear), ..egui::TextureOptions::LINEAR };
    let tex = ctx.load_texture(name, decode_png(png), options);
    ctx.data_mut(|d| d.insert_temp(id, tex.clone()));
    tex
}

/// Allocates and paints the "R" logo `height` points tall, centred, in the variant for the theme on screen.
pub(crate) fn logo(ui: &mut Ui, height: f32) {
    let (name, png) = logo_png(crate::theme::Tokens::get(ui.ctx()).dark);
    let tex = texture(ui.ctx(), name, png);
    let size = egui::vec2(height * tex.aspect_ratio(), height);
    ui.vertical_centered(|ui| {
        let (r, _) = ui.allocate_exact_size(size, egui::Sense::hover());
        ui.painter().image(tex.id(), r, Rect::from_min_max(pos2(0.0, 0.0), pos2(1.0, 1.0)), Color32::WHITE);
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_icon_decodes_to_a_rounded_128_px_tile() {
        let img = decode();
        assert_eq!(img.size, [128, 128]);
        // Rounded corners: the corner pixel is transparent, the centre opaque.
        assert_eq!(img.pixels[0].a(), 0);
        assert_eq!(img.pixels[64 * 128 + 64].a(), 255);
    }

    #[test]
    fn both_logo_variants_decode_with_transparency() {
        for png in [MARK_PNG, MARK_LIGHT_PNG] {
            let img = decode_png(png);
            assert!(img.size[0] > 1 && img.size[1] > 1);
            assert!(img.pixels.iter().any(|p| p.a() == 0) && img.pixels.iter().any(|p| p.a() == 255));
        }
    }
}
