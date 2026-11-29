# Accessibility in Nodvard Deck

Last updated: 2026-11-29 (version 0.15.0)

This page describes what works today, what does not work yet, and how to tell us about a barrier.

## What works today

- **Keyboard:** the main pages, menus, dialogs and forms can be used with `Tab` and `Enter` (see *Known
  limits* for exceptions). Focused elements have a visible outline. `Ctrl+K` (`Cmd+K` on macOS) opens the
  search and jump menu, `Esc` closes it.
- **Screen readers:** buttons, icons, tables and dialogs are built with roles and labels, and status messages
  use live regions. Because we have not run a full screen reader test yet, some labels or announcements may
  still be missing. The page language is set to German (`lang="de"`), so screen readers use a German voice.
- **Reduced motion:** if reduced motion is enabled in your system settings, the few animations in the
  interface do not play.
- **Narrow windows:** the layout adapts to narrow windows down to phone width.

## Known limits

- **Languages:** the interface is in German. English is available for the documentation, not yet for the
  interface.
- **No full audit yet:** we have not tested Nodvard Deck with an automated accessibility checker or with a
  complete screen reader walkthrough. Some charts, the terminal and the file editor may be hard to use
  without a mouse or without sight.
- **Color and contrast:** colors and contrast were not checked against a standard. Some secondary text may
  be too faint, and some states or charts may rely mainly on color.
- **Mobile app:** Nodvard Link (Android) shows Deck in an embedded view and inherits the same limits.

## Report a barrier

If something blocks you, please [open an issue](https://github.com/Nodvard/deck/issues/new/choose) with the
*Bug report* template and describe:

- what you wanted to do and where it failed,
- which browser and, if you use one, which assistive technology,
- whether it happens every time.

You can also ask in the [Discord](https://discord.gg/gTTs7qMabt). We read every report. We cannot promise a
date for a fix, but barriers that stop someone from using Deck at all come first.
