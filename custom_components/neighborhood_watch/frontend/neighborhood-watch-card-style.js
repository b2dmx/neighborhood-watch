// The card's styles.
export const STYLE = `
  :host { display: block; container-type: inline-size; }
  .section > h2, .whole > h2 { cursor: pointer; user-select: none; }
  .foldbtn:focus-visible { outline: 2px solid var(--primary-color); outline-offset: 2px; border-radius: 4px; }
  img.broken { opacity: .3; }
  .thumb.gone { display: flex; align-items: center; justify-content: center; font-size: .8em; color: var(--secondary-text-color); border: 1px dashed var(--divider-color); box-sizing: border-box; }
  .part { display: contents; }
  .lbmark { position: absolute; top: max(12px, calc(env(safe-area-inset-top, 0px) + 8px)); left: max(14px, env(safe-area-inset-left, 0px)); z-index: 2; min-height: 44px; touch-action: manipulation; padding: 0 16px; border-radius: 999px; border: none; font: inherit; font-weight: 500; cursor: pointer; background: var(--secondary-background-color); color: var(--primary-text-color); }
  .lbmark[aria-pressed="true"] { background: var(--primary-color); color: var(--text-primary-color, #fff); }
  .lbask { position: absolute; bottom: calc(52px + env(safe-area-inset-bottom, 0px)); left: 50%; transform: translateX(-50%); z-index: 2; width: max-content; display: flex; flex-wrap: wrap; gap: 8px; justify-content: flex-end; max-width: 94%; }
  .lbask button, .lbask select { touch-action: manipulation; min-height: 44px; border-radius: 999px; padding: 0 16px; border: none; font: inherit; font-weight: 500; cursor: pointer; background: var(--secondary-background-color); color: var(--primary-text-color); }
  .lbask .lbright { background: var(--primary-color); color: var(--text-primary-color, #fff); }
  .lbask select { border: 1px solid var(--divider-color); }
  .lbask button:focus-visible, .lbask select:focus-visible, .lbmark:focus-visible, .lbclose:focus-visible { outline: 2px solid var(--primary-color); outline-offset: 2px; }
  .lbbox { position: absolute; z-index: 1; border: 2px solid var(--primary-color); background: color-mix(in srgb, var(--primary-color) 18%, transparent); pointer-events: none; }
  .lbbox[hidden] { display: none; }
  .section > h2::after { content: "▾"; margin-left: 6px; display: inline-block; transition: transform .15s; }
  .nofold .section > h2 { cursor: auto; user-select: auto; }
  .nofold .section > h2::after { content: none; }
  .section.folded > h2::after { transform: rotate(-90deg); }
  .section.folded > :not(h2) { display: none; }
  ha-card { padding: 16px; }
  .subhead { font-size: .85em; font-weight: 600; margin: 14px 0 8px; color: var(--secondary-text-color); text-transform: uppercase; letter-spacing: .04em; }
  h2 { font-size: 1em; font-weight: 600; margin: 0 0 8px; color: var(--secondary-text-color); text-transform: uppercase; letter-spacing: .04em; }
  .section + .section, .section + .side, .side + .section { margin-top: 18px; }
  .part + .part > .section:first-child, .part + .part > .side:first-child { margin-top: 18px; }
  .side { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(300px, 100%), 1fr)); gap: 18px 28px; align-items: start; }
  .side > .section { margin-top: 0; min-width: 0; }
  .grid { display: grid; grid-template-columns: repeat(__COLS__, minmax(0, 1fr)); gap: 12px; }
  .tile { border-radius: 18px; overflow: hidden; background: var(--secondary-background-color); border: 2px solid transparent; display: flex; flex-direction: column; }
  .tile.is-live { border-color: var(--success-color, #43a047); }
  .tile.is-missing { border-color: var(--error-color, #db4437); }
  .pic { position: relative; height: __PH__px; cursor: pointer; }
  /* Hover and keyboard focus: a faint layer of the text colour over what's tappable (the theme's
     state layers: 8% on hover, 10% on focus). Cards never move or resize. */
  .pic::after { content: ""; position: absolute; inset: 0; background: var(--primary-text-color); opacity: 0; pointer-events: none; transition: opacity .2s; }
  .tile, .rev { transition: background-color .2s; }
  .pic:focus-visible, [data-zoom]:focus-visible { outline: 2px solid var(--primary-color); outline-offset: -2px; }
  .pic:focus-visible::after { opacity: .1; }
  @media (hover: hover) {
    .pic:hover::after { opacity: .08; }
    .tile:hover, .rev:hover { background: color-mix(in srgb, var(--primary-text-color) 8%, var(--secondary-background-color)); }
    img[data-zoom]:hover { filter: brightness(1.08); }
  }
  @media (prefers-reduced-motion: reduce) { .pic::after, .tile, .rev { transition: none; } }
  .pic img, .nophoto { display: block; width: 100%; height: 100%; object-fit: cover; }
  .nophoto { display: flex; align-items: center; justify-content: center; color: var(--disabled-text-color);
    background: linear-gradient(135deg, var(--secondary-background-color), var(--card-background-color)); }
  .over { position: absolute; left: 0; right: 0; bottom: 0; padding: 22px 12px 8px; color: var(--primary-text-color);
    background: linear-gradient(to top, color-mix(in srgb, var(--primary-background-color) 80%, transparent), transparent); }
  .nophoto + .over { color: var(--primary-text-color); background: none; }
  .nophoto canvas.sprite { width: 82%; height: 82%; object-fit: contain; image-rendering: pixelated; margin-bottom: 14%; }
  canvas.wsprite { width: 40px; height: 40px; image-rendering: pixelated; vertical-align: middle; margin-right: 6px; }
  .over .name { font-weight: 600; font-size: 1.1em; }
  .over .status { font-size: .85em; opacity: .9; color: inherit; }
  .over .live { color: var(--success-color); }
  .badges { position: absolute; top: 8px; left: 8px; right: 8px; display: flex; flex-wrap: wrap; gap: 4px; }
  .badge { font-size: .72em; padding: 2px 8px; border-radius: 999px; background: color-mix(in srgb, var(--primary-background-color) 75%, transparent); color: var(--primary-text-color); }
  .badge.dim { opacity: .8; }
  .badge.alarm { background: var(--error-color, #db4437); color: var(--text-primary-color, #fff); font-weight: 600; }
  .toggles { display: flex; gap: 4px; padding: 6px; }
  .tog { flex: 1; display: flex; flex-direction: column; align-items: center; gap: 1px; padding: 6px 2px; border: none; border-radius: 12px;
    background: transparent; color: var(--secondary-text-color); font: inherit; font-size: .7em; cursor: pointer; --mdc-icon-size: 20px; }
  .tog:hover { background: var(--card-background-color); }
  .tog.on { color: var(--primary-color); }
  .tog.alarm { color: var(--error-color, #db4437); }
  .whole > h2.title { font-size: 1.3em; font-weight: 500; text-transform: none; letter-spacing: 0; color: var(--primary-text-color); margin: 0; }
  .whole > .inner { margin-top: 12px; }
  .whole.folded > .inner { display: none; }
  .status { font-size: .9em; margin-top: 2px; color: var(--primary-text-color); }
  .muted, .dim { color: var(--secondary-text-color); }
  .live { color: var(--success-color, #43a047); font-weight: 600; }
  .chips { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 6px; }
  .chip { font: inherit; font-size: .8em; padding: 3px 10px; border-radius: 999px; border: 1px solid var(--divider-color); background: transparent; color: var(--primary-text-color); cursor: default; min-height: 32px; }
  button.chip { cursor: pointer; }
  .chip.alarm { background: var(--error-color, #db4437); border-color: var(--error-color, #db4437); color: var(--text-primary-color, #fff); }
  .row { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; padding: 6px 0; border-bottom: 1px solid var(--divider-color); cursor: pointer; }
  .row:last-child { border-bottom: none; }
  .rname { font-weight: 600; min-width: 90px; }
  .rinfo { flex: 1; font-size: .92em; }
  .rcount { font-size: .85em; color: var(--secondary-text-color); white-space: nowrap; }
  .mini { font: inherit; width: 36px; height: 36px; flex: none; border-radius: 50%; border: 1px solid var(--divider-color); background: transparent; color: var(--primary-text-color); cursor: pointer; }
  .mini:disabled { opacity: .4; }
  .empty { color: var(--secondary-text-color); }
  .floats { position: fixed; z-index: 9; bottom: 16px; left: 50%; transform: translateX(-50%); width: min(440px, calc(100vw - 24px)); display: flex; flex-direction: column; gap: 8px; }
  .note { box-sizing: border-box; display: flex; flex-direction: column; gap: 6px; padding: 12px; border-radius: 16px; background: var(--card-background-color); color: var(--primary-text-color); border: 1px solid var(--divider-color); box-shadow: 0 4px 16px rgba(0, 0, 0, .35); }
  .note.slim { flex-direction: row; align-items: center; gap: 10px; padding: 8px 10px 8px 16px; }
  .note.slim span { flex: 1; font-size: .9em; }
  .allpanel.noted { padding-bottom: 96px; }
  .allpanel.noted2 { padding-bottom: 160px; }
  .note .acts.end { justify-content: flex-end; }
  .note select, .note textarea { font: inherit; padding: 6px; border-radius: 8px; border: 1px solid var(--divider-color); background: var(--secondary-background-color); color: var(--primary-text-color); }
  .actday { margin: 14px 0 2px; font-size: .95em; }
  .act { display: flex; flex-wrap: wrap; align-items: center; gap: 6px 12px; padding: 8px 0; border-top: 1px solid var(--divider-color); }
  .actinfo { flex: 1 1 200px; min-width: 0; overflow-wrap: anywhere; }
  .actpics { display: flex; gap: 4px; overflow-x: auto; max-width: 100%; min-height: 54px; align-items: center; }
  .actpics .thumb { width: 72px; height: 54px; flex: none; border-radius: 8px; }
  .lbask input { min-height: 40px; flex: 1; min-width: 160px; border-radius: 999px; padding: 0 16px; font: inherit; border: 1px solid var(--divider-color); background: var(--secondary-background-color); color: var(--primary-text-color); }
  .revempty { padding: 6px 0; }
  .revgrid { display: grid; grid-template-columns: repeat(auto-fill, minmax(230px, 1fr)); gap: 10px; }
  .rev { display: flex; flex-direction: column; gap: 3px; padding: 6px; border-radius: 14px; background: var(--secondary-background-color); min-width: 0; }
  .revname { font-size: .95em; overflow-wrap: anywhere; }
  .rev[data-need] .thumb { object-fit: contain; background: #000; }  /* the whole photo: the animal may be at its edge */
  .rev[data-need] .acts { justify-content: flex-end; }
  .rev .why { color: var(--warning-color, #ffa600); }
  .small { font-size: .8em; }
  .rev .acts { gap: 4px; }
  .rev .acts { margin-top: auto; }  /* answers line up when one title wraps */
  .rev select { flex: 1; min-width: 0; font-size: .85em; }
  .rev input.typed { flex: 1; min-width: 0; font: inherit; font-size: .85em; padding: 4px 10px; min-height: 32px; border-radius: 999px; border: 1px solid var(--divider-color); background: transparent; color: var(--primary-text-color); color-scheme: light dark; }
  .thumb { width: 100%; aspect-ratio: 4 / 3; object-fit: cover; border-radius: 10px; background: var(--card-background-color); cursor: zoom-in; display: block; }
  .allpanel { position: fixed; inset: 0; z-index: 9; overflow-y: auto; box-sizing: border-box; padding: 0 16px 16px; background: var(--primary-background-color); color: var(--primary-text-color); }
  .allhead { position: sticky; top: 0; z-index: 1; display: flex; align-items: center; justify-content: space-between; padding: 12px 0; background: var(--primary-background-color); }
  .allhead h2 { margin: 0; }
  .allclose { font-size: 22px; width: 40px; height: 40px; border-radius: 50%; border: none; background: var(--secondary-background-color); color: var(--primary-text-color); cursor: pointer; }
  .allclose:focus-visible { outline: 2px solid var(--primary-color); outline-offset: 2px; }
  .lightbox { position: fixed; inset: 0; z-index: 10; touch-action: none; overscroll-behavior: contain; background: color-mix(in srgb, var(--primary-background-color) 92%, transparent); display: flex; align-items: center; justify-content: center; overflow: hidden; }
  .lbimg { max-width: 96vw; max-height: 92vh; max-height: 92dvh; border-radius: 8px; cursor: zoom-in; touch-action: none; user-select: none; -webkit-user-select: none; -webkit-touch-callout: none; -webkit-user-drag: none; transform-origin: center; }
  .lightbox.asking .lbimg { max-height: calc(100vh - 220px); max-height: calc(100dvh - 220px); }
  .lbhint { position: absolute; z-index: 2; bottom: calc(12px + env(safe-area-inset-bottom, 0px)); left: 50%; transform: translateX(-50%); padding: 4px 12px; border-radius: 999px; background: var(--secondary-background-color); color: var(--primary-text-color); font-size: .8em; pointer-events: none; width: max-content; max-width: calc(100% - 24px); box-sizing: border-box; text-align: center; }
  .lbclose { position: absolute; z-index: 2; top: max(12px, calc(env(safe-area-inset-top, 0px) + 8px)); right: max(14px, env(safe-area-inset-right, 0px)); font-size: 22px; width: 44px; height: 44px; touch-action: manipulation; border-radius: 50%; border: none; background: var(--secondary-background-color); color: var(--primary-text-color); cursor: pointer; }
  .thumb.broken { opacity: .3; }
  .acts { display: flex; gap: 6px; align-items: center; margin-top: 4px; flex-wrap: wrap; }
  input[data-folder] { flex: 1; min-width: 180px; font: inherit; padding: 6px 12px; border-radius: 999px; border: 1px solid var(--divider-color); background: transparent; color: var(--primary-text-color); }
  select { font: inherit; padding: 4px 8px; border-radius: 999px; border: 1px solid var(--divider-color); background: transparent; color: var(--primary-text-color); color-scheme: light dark; min-height: 32px; }
  select option { background-color: var(--primary-background-color, #111); color: var(--primary-text-color); }
  @media (max-width: 500px) { .lbask { width: calc(100% - 24px); max-width: none; bottom: calc(60px + env(safe-area-inset-bottom, 0px)); } .lbask select { flex: 1 1 100%; } }
  @container (max-width: 500px) { .grid { grid-template-columns: repeat(__SMALLCOLS__, minmax(0, 1fr)); } }
  /* Bars and buttons over photos are solid, even when the theme's card colour is see-through. */
  .note, .lbask button, .lbask select, .lbask input { background: var(--primary-background-color, #1c1c1c); }
  .lbask .lbright { background: var(--primary-color); }
  @supports (color: rgb(from red r g b)) {
    /* The theme's own tint, laid over a solid copy of its page colour. */
    .note { background: linear-gradient(var(--card-background-color, transparent), var(--card-background-color, transparent)), rgb(from var(--primary-background-color, #1c1c1c) r g b / 1); }
    .lbask button:not(.lbright), .lbask select, .lbask input { background: linear-gradient(var(--secondary-background-color, transparent), var(--secondary-background-color, transparent)), rgb(from var(--primary-background-color, #2a2a2a) r g b / 1); }
  }
`;
