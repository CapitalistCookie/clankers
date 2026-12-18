# Vendored third-party assets

Served locally (not from a CDN) so the dashboard has no external runtime
dependency and loads instantly even on slow/offline networks.

| File | Package | Version | License |
|------|---------|---------|---------|
| `xterm.min.js`, `xterm.min.css` | [@xterm/xterm](https://github.com/xtermjs/xterm.js) | 5.5.0 | MIT © The xterm.js authors |
| `addon-fit.min.js` | @xterm/addon-fit | 0.10.0 | MIT © The xterm.js authors |
| `addon-webgl.min.js` | @xterm/addon-webgl | 0.18.0 | MIT © The xterm.js authors |
| `addon-web-links.min.js` | @xterm/addon-web-links | 0.11.0 | MIT © The xterm.js authors |
| `qrcode.js` | [qrcode-generator](https://github.com/kazuhikoarase/qrcode-generator) | 1.4.4 | MIT © Kazuhiko Arase |
| `marked.min.js` | [marked](https://github.com/markedjs/marked) | — | MIT © Christopher Jeffrey |
| `purify.min.js` | [DOMPurify](https://github.com/cure53/DOMPurify) | — | Apache-2.0 / MPL-2.0 © Cure53 |
| `fonts/instrument-serif-*.woff2`, `fonts.css` | [Instrument Serif](https://fonts.google.com/specimen/Instrument+Serif) | v5 | SIL OFL 1.1 |
| `fonts/outfit-*.woff2`, `fonts.css` | [Outfit](https://fonts.google.com/specimen/Outfit) | variable | SIL OFL 1.1 |
| `fonts/jetbrains-mono-*.woff2`, `fonts.css` | [JetBrains Mono](https://fonts.google.com/specimen/JetBrains+Mono) | v24 variable | SIL OFL 1.1 |

To update: re-download the pinned version from jsdelivr/npm (or Google Fonts WOFF2) and replace the file.
