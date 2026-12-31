# Trackpad page

The page shown by the trackpad (web view) entity. It comes from [LG TV Trackpad](https://github.com/andysub/Unfolded-LG-trackpad)
1.5.4 (commit `eff09b0`, folder `src/public`) by andysub, under the [MIT license](LICENSE).

Changes made here, to serve one page per TV under its own path:

- `index.html`, `style.css`: relative paths for the style sheet, the script and the theme pictures.
- `app/01-link.js`: the WebSocket address is relative to the page.
- `app/07-buttons.js`: *Pointer* tapped again while it is on asks for a new pointer connection (`renew`).

Nothing else is changed, so a newer version of the page can be copied over and these changes made again. The files in `app` share
one scope: `src/trackpad.py` joins them in the order of their numbers into the `app.js` that the page loads.
