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
| `highlight.min.js` | [@highlightjs/cdn-assets](https://github.com/highlightjs/highlight.js) | 11.13.0 | BSD-3-Clause © 2006 Ivan Sagalaev and contributors |
| `katex.min.js`, `katex.min.css`, `fonts/KaTeX_*.woff2` | [KaTeX](https://github.com/KaTeX/KaTeX) | 0.19.1 | MIT © Khan Academy and other contributors |
| `fonts/julia-mono-*.woff2`, `fonts.css` | [JuliaMono](https://github.com/cormullion/juliamono) | 0.63.2 | SIL OFL 1.1 © 2020-2025 cormullion |
| `fonts/instrument-serif-*.woff2`, `fonts.css` | [Instrument Serif](https://fonts.google.com/specimen/Instrument+Serif) | v5 | SIL OFL 1.1 |
| `fonts/outfit-*.woff2`, `fonts.css` | [Outfit](https://fonts.google.com/specimen/Outfit) | variable | SIL OFL 1.1 |
| `fonts/jetbrains-mono-*.woff2`, `fonts.css` | [JetBrains Mono](https://fonts.google.com/specimen/JetBrains+Mono) | v24 variable | SIL OFL 1.1 |

To update: re-download the pinned version from jsdelivr/npm (or Google Fonts WOFF2) and replace the file.

`highlight.min.js` is the package's core and 18 of its languages in one classic script. Build it in
the unpacked package (`npm pack @highlightjs/cdn-assets`):

```bash
{ sed -e 's/^class e{/var hljs=(()=>{"use strict";class e{/' -e 's/export{te as default};$/return te})();/' es/core.min.js; echo
  for l in bash c cpp css diff dockerfile go ini javascript json markdown python rust shell sql typescript xml yaml; do
    cat languages/$l.min.js; echo; done; } > highlight.min.js
```

`katex.min.css` is the file of the package without its `woff` and `ttf` addresses (each browser here takes
`woff2`). `julia-mono-*.woff2` are three parts of `JuliaMono-Regular.woff2`: the characters of the
`unicode-range` of each one in `fonts.css`, made with
`pyftsubset JuliaMono-Regular.woff2 --unicodes=RANGE --flavor=woff2 --no-hinting --desubroutinize`
(`--layout-features=` empty for `symbols`, `mark,mkmk,ccmp` for `math` and `more`).
