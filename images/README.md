# Product images

Each product card loads `images/<id>.svg`, where `<id>` is the product `id` in the
`PRODUCTS` array of `index.html`. These are custom illustrations drawn for this site
(not photos of the exact products), so there are no licensing or attribution issues.

| File | Product |
| --- | --- |
| `g203.svg` | Logitech G203 Wired Gaming Mouse |
| `strip.svg` | Govee 16.4ft RGBIC LED Strip Lights |
| `bengoo.svg` | BENGOO G9000 Stereo Gaming Headset |
| `m602.svg` | Redragon M602 Wired RGB Gaming Mouse |
| `fifine.svg` | FIFINE K669B USB Condenser Microphone |
| `qck.svg` | SteelSeries QcK Gaming Mouse Pad |
| `deathadder.svg` | Razer DeathAdder Essential Gaming Mouse |
| `bars.svg` | Govee Smart LED Light Bars |

Replace any file with your own artwork or photo (keep a 4:3 shape, such as 800x600).
If you switch to `.jpg` or `.png`, change the extension in the `<img src>` in
`renderProducts()`. A missing file falls back to a glowing SVG icon.
