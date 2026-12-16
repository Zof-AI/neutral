# Floating New Agent panel

On macOS, the desktop app's ⇧⌘Space opens a small New Agent panel over whatever
app is in front, without switching to Zof Neutral. The user types a prompt, picks
where it runs, and presses ⌘↵: the session opens in a Zof Neutral window that
comes forward, and the panel hides. Escape hides the panel, keeps the draft, and
leaves the user in the app they were in. It is behind the `floating_composer` release flag,
off by default.

## Sub-features

- `open`: ⇧⌘Space from any app shows the panel on the pointer's display without
  activating Zof Neutral; pressing it again while the panel is up focuses it rather
  than hiding it. Whenever the panel takes the keyboard, the prompt does too,
  with the caret after any kept draft, so the user can type at once.
- `preload`: a few seconds after a Zof Neutral window can open the panel, the app
  builds it out of sight, so the first ⇧⌘Space shows a composer that's already
  loaded. The panel comes on screen once its page has rendered, or after a second
  if its page never says so, and never with a loading overlay or splash. A panel
  built ahead and never opened is let go when no window of its server can open it
  any more.
- `dismiss`: Escape, the panel's Close button and ⌘W hide it, and so does
  focusing a Zof Neutral window, except while the panel's file picker is open.
  The draft, attachments and choices survive until the next open. Put away after
  opening over another app, the panel goes back to that app instead of raising an
  Zof Neutral window.
- `find`: with the CodeMirror prompt editor (`chat_composer_codemirror`), ⌘F in
  the panel's prompt opens a find bar for the prompt text, with previous and next
  match, match case and close. Only the panel's prompt has it; in a main window
  ⌘F stays the window's own find.
- `launch`: ⌘↵ (shown beside the send button; plain ↵ adds a line) or the send
  button creates the session on the chosen host and folder, or in a new
  sandbox. The session opens in a Zof Neutral window of the same
  server, which comes forward, and the panel hides. A main window that has the
  session's chat open and can send it takes the first message and sends it
  through its own chat, so its bubble stays on screen while the agent starts;
  otherwise the panel delivers it once. A successful launch clears the panel for
  the next prompt.
- `launch-failure`: when the first message can't be delivered (the server never
  stored it, or the runner refused it), the panel keeps the prompt and says why.
  When the main window sent it, a failure shows in that session's chat instead,
  as any failed send does; the panel has already cleared.
- `locations`: the panel offers the same online hosts as the main window's
  composer, plus This Mac and a new sandbox; when it picks a host itself, This
  Mac comes first. Offline hosts other than This Mac are hidden, with a line
  saying the main window has them. A selected host that goes offline stays
  listed, disabled, and the panel won't start there. The import prompt and the
  page heading are hidden.
- `links`: links in the panel to Settings pages open in a Zof Neutral window, which
  comes forward.
- `sign-out`: signing out of the server closes its panel.
- `gate`: off unless the server enables `floating_composer`, and only in the
  desktop app on macOS. With it off, ⇧⌘Space is not registered and `/compose/floating`
  shows "Page not found".

## How to get to it (user POV)

- Desktop app on macOS, from any app or Space: press ⇧⌘Space while a Zof Neutral
  window of a server with the flag on is open. The panel opens for the server of
  the most recently focused Zof Neutral window.
- Settings → General → Desktop app → **Open New Agent from anywhere**, marked
  System-wide, turns ⇧⌘Space off or records another chord. The row shows only with the flag on, in a
  desktop app that can show the panel. A chord **Show Zof Neutral from anywhere**
  already uses is refused.
- When another app holds the chord, the row says which chord is taken and offers
  **Use ⌃⌥⇧Space instead**, a free chord the app checked. Allowing it in the macOS
  dialog saves that chord and turns the shortcut on. Declining saves nothing.
- The same Desktop app group also holds **Widen window when opening the right
  sidebar**; see [sessions](sessions.md).
- There is no menu, Dock or command-palette entry yet.

## Driving it with the repro environment

Preconditions: a Mac, the desktop app built from this checkout, and a server
started with `ZOF_NEUTRAL_FEATURES=floating_composer`. Browser and E2E lanes can't
drive a second, non-activating desktop window, so the panel is checked by hand.
Follow the [verification skill](skills/verify-zof-neutral/SKILL.md) for the server.

1. Open the desktop app and sign in. Switch to another app, such as Notes, and
   press ⇧⌘Space. The panel appears over Notes, and Notes stays the active app.
2. Type a prompt and press Escape. The panel hides. Press ⇧⌘Space again: the
   prompt is still there.
3. Pick This Mac and a folder, then press ⌘↵. The panel hides, and the Zof Neutral
   window comes forward showing the new session, which receives the prompt.
4. Repeat with a new sandbox when the server has a sandbox provider, and with
   another online host when one is connected.
5. With a host offline, open the host menu: it isn't listed, and a line says
   offline hosts are in the main window.
6. In Settings → General, turn **Open New Agent from anywhere** off: ⇧⌘Space
   reaches other apps. Turn it on, record ⌃⌥Space and allow it: ⌃⌥Space opens the
   panel. Try the **Show Zof Neutral from anywhere** chord: it's refused.
7. Restart the server without the flag and reload the app. ⇧⌘Space reaches other
   apps again, and `/compose/floating` shows "Page not found".

Component and unit coverage for each part:

- Flag default and `/v1/info` exposure: `packages/neutral/tests/server/test_feature_flags.py`.
- The main window announcing that it can show the panel:
  `apps/web/src/hooks/useFloatingComposerSupport.test.ts`.
- The route's flag and desktop gate: `apps/web/src/App.test.tsx`.
- The page, Escape and the launch's delivery, failure and reset:
  `apps/web/src/shell/floatingComposer/FloatingComposerPage.test.tsx` and
  `apps/web/src/shell/floatingComposer/floatingLaunch.test.ts`.
- New Chat inside the panel and its locations:
  `apps/web/src/shell/NewChatDialog.flow.test.tsx` and
  `apps/web/src/shell/floatingComposer/panelDestinations.test.ts`.
- The Settings row and the shortcut calls by id:
  `apps/web/src/pages/settings/GlobalShortcutControl.test.tsx`,
  `apps/web/src/pages/SettingsPage.test.tsx`,
  `apps/desktop/test/update-main.test.js` and
  `apps/desktop/test/preload_update.test.js`.
- The desktop panel window, its targeting, frame and shortcut:
  `apps/desktop/test/floating_composer_window.test.js`,
  `apps/desktop/test/floating_composer_support.test.js`,
  `apps/desktop/test/floating_composer_frame.test.js` and
  `apps/desktop/test/globalShowShortcut.test.js`.

## Gotchas

- macOS only. On Windows and Linux the shortcut is never registered.
- ⇧⌘Space does nothing until a Zof Neutral window has loaded a page of a server
  with the flag on. Reloading or navigating a window to another server makes it
  announce again; a window still showing an older web bundle doesn't count.
- Turning the flag off on a running server doesn't unregister ⇧⌘Space until the
  Zof Neutral windows reload.
- A few seconds after a Zof Neutral window loads, the panel is built out of sight,
  so a press shows a loaded composer. A press before then, or after the panel's
  page crashed, builds it on the spot and shows it once its page is ready, at most
  a second later. Later presses reuse the hidden panel.
- The panel never activates Zof Neutral, so putting it away leaves the user in the
  app they were in. If Zof Neutral was hidden (⌘H), opening the panel shows its other
  windows again, as macOS does for any window of a hidden app.
- The panel's draft lives in that panel's page: it survives hiding, but not
  quitting the app or a rebuilt panel.
- A panel that needs to sign in again closes instead of signing in inside the panel.
- A second ⇧⌘Space on a visible panel that lost focus may not bring keyboard
  focus back to it; click the panel.
