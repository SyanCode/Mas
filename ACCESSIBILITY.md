# Accessibility

We want everyone to be able to run their server with Mas, including people who use a keyboard, a screen reader,
zoom or reduced motion. We aim for [WCAG 2.2](https://www.w3.org/TR/WCAG22/) level AA.

**Where we are:** Mas is in beta and has not had an accessibility audit. We do not claim that it conforms to WCAG.

## What exists today

- Menus, dialogs, tabs, selects and switches mostly use [Radix UI](https://www.radix-ui.com/) components, which handle
  the keyboard and focus.
- Many icon buttons and controls have a text label for screen readers.
- Animations and transitions are turned off when the system asks for reduced motion.
- The dashboard has light and dark themes, and the language of the page follows the language you choose
  (English, French, Spanish, German).
- Much of what the dashboard does can also be done with the `mas` command in a terminal.

## Supported environments

We aim to support the current versions of Firefox, Chrome, Edge and Safari. No combination of browser and screen reader
is tested regularly yet: reports that name yours are very useful.

## Known limitations

- No systematic test has been made with a screen reader, with the keyboard only, or of color contrast in every theme.
- Charts, the traffic map and the desktop view are mainly visual and may lack a full text equivalent.
- Log and terminal output is long plain text, without landmarks to move through it.
- The sites and apps you host with Mas are your own: this page does not cover them.

## Report a barrier

[Open an issue](https://github.com/SyanCode/Mas/issues/new?template=accessibility.yml) with the accessibility form, or
write to [syan@sxnweb.fr](mailto:syan@sxnweb.fr) if you prefer not to post in public. Tell us the page, what you were trying to do, and your browser
and assistive technology. A barrier that stops someone from doing a task is treated as a bug.

Contributions are welcome too: see [CONTRIBUTING.md](CONTRIBUTING.md).
