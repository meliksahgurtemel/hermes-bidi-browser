// hermes-bidi-browser: prefs copied into every dedicated automation profile (Zen, Firefox, LibreWolf).
// Firefox re-applies user.js on each start, so edits here take effect on the next launch.

// Privacy guard: stop the remote agent from rewriting this profile with its "automation
// recommended" prefs (which turn off updates, safe browsing and more). The profile keeps
// behaving like a normal browser.
user_pref("remote.prefs.recommended", false);

// Since the recommended prefs are off, skip the first-run screens ourselves so a fresh
// profile is usable right away.
user_pref("zen.welcome-screen.seen", true);
user_pref("browser.aboutwelcome.enabled", false);
user_pref("browser.shell.checkDefaultBrowser", false);
user_pref("browser.startup.homepage_override.mstone", "ignore");
user_pref("startup.homepage_welcome_url", "");
user_pref("startup.homepage_welcome_url.additional", "");
user_pref("datareporting.policy.dataSubmissionPolicyBypassNotification", true);
user_pref("toolkit.telemetry.reportingpolicy.firstRun", false);

// Don't show the "restore previous session" page after a killed automation run, and don't
// block closing with a confirmation dialog.
user_pref("browser.sessionstore.resume_from_crash", false);
user_pref("browser.tabs.warnOnClose", false);
user_pref("browser.warnOnQuit", false);

// Don't steal window or tab focus when pages open new tabs (target="_blank", window.open),
// and keep background automation tabs responsive instead of clamping timers to 1000 ms.
user_pref("browser.tabs.loadInBackground", true);
user_pref("browser.tabs.loadDivertedInBackground", true);
user_pref("dom.disable_window_flip", true);
user_pref("dom.min_background_timeout_value", 10);
