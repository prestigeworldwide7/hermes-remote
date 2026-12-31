-- consent_click.applescript <buttonName> [textToken]
--
-- Presses a button BY NAME on the on-screen macOS consent dialog.
-- Prints "CLICKED|<host>|<button name>" on success, or an error string.
--
-- The optional textToken restricts the press to a dialog whose wording
-- contains that token. It keeps a refusal aimed at the prompt the panel
-- actually showed: another app's unrelated "Deny" button must not be
-- pressed by accident.
--
-- See consent_find.applescript for why this path exists at all.
--
-- Same AppleScript rules:
--   * must be wrapped in `tell application "System Events"`
--   * button names read as a list, not one at a time
--   * a `try` nested inside a `repeat` inside a `try` does not compile
--
-- Why this walks every window, and why it uses AXPress
-- ---------------------------------------------------
-- macOS keeps TWO windows for some consent dialogs: a disabled copy and the
-- live one. The keychain prompt is one of them -- window 1 can list the same
-- buttons, all disabled. So this looks for the named button in every window
-- of the host and prefers the window where that button is ENABLED.
--
-- And it presses with `perform action "AXPress"` rather than `click`.
-- `click` reported success on the keychain prompt while the dialog stayed
-- open: that click is swallowed, so the caller was told a refusal had been
-- delivered when nothing had happened. AXPress actually dismisses it. The
-- caller re-reads the dialog afterwards either way, so a press that still
-- does nothing is reported as "the prompt is still open".
on run argv
	set wantName to item 1 of argv
	set wantText to ""
	try
		set wantText to item 2 of argv
	end try
	set out to "NO_DIALOG"
	tell application "System Events"
		set hosts to {"UserNotificationCenter", "CoreServicesUIAgent", "SecurityAgent"}
		repeat with h in hosts
			set res to my clickHost(h, wantName, wantText)
			if res is not "NO_DIALOG" and out is "NO_DIALOG" then set out to res
		end repeat
	end tell
	return out
end run

-- clickHost(hostName, wantName, wantText) -> "CLICKED|host|name" | "NO_DIALOG"
on clickHost(hostName, wantName, wantText)
	set out to "NO_DIALOG"
	set fallbackWi to 0
	set fallbackIdx to 0
	tell application "System Events"
		set p to missing value
		try
			set p to first process whose name is hostName
		end try
		if p is missing value then return out
		set winCount to 0
		tell p
			try
				set winCount to count of windows
			end try
		end tell
		repeat with wi from 1 to winCount
			set winText to ""
			tell p
				try
					repeat with t in (every static text of window wi)
						try
							set winText to winText & (value of t as text) & " "
						end try
					end repeat
				end try
			end tell
			if wantText is not "" and winText does not contain wantText then
				-- A different dialog: never press it.
			else
				set btnNames to {}
				tell p
					try
						set btnNames to name of every button of window wi
					end try
				end tell
				set idx to 0
				set i to 0
				repeat with nm in btnNames
					set i to i + 1
					if (nm as text) is wantName then set idx to i
				end repeat
				if idx > 0 then
					set isLive to false
					tell p
						try
							set isLive to (enabled of button idx of window wi)
						end try
					end tell
					if isLive then
						set out to my pressIt(p, wi, idx, hostName, wantName)
						if out is not "NO_DIALOG" then return out
					else
						if fallbackIdx is 0 then
							set fallbackWi to wi
							set fallbackIdx to idx
						end if
					end if
				end if
			end if
		end repeat
		if fallbackIdx > 0 then
			-- Every copy read as disabled. Try the best match anyway: the
			-- enabled flag can read false on the live copy while the button
			-- still responds.
			set out to my pressIt(p, fallbackWi, fallbackIdx, hostName, wantName)
		end if
	end tell
	return out
end clickHost

-- pressIt(p, wi, idx, hostName, wantName) -> "CLICKED|host|name" | "NO_DIALOG"
on pressIt(p, wi, idx, hostName, wantName)
	set out to "NO_DIALOG"
	tell application "System Events"
		tell p
			-- Bring the alert forward first: a press aimed at a background
			-- dialog is swallowed. The action succeeds and the alert stays
			-- on screen.
			try
				set frontmost to true
			end try
			try
				delay 0.2
			end try
			try
				perform action "AXPress" of button idx of window wi
				set out to "CLICKED|" & (hostName as text) & "|" & wantName & "|win=" & wi & "|idx=" & idx
			on error
				set out to "PRESS_FAILED|" & (hostName as text) & "|" & wantName
			end try
		end tell
	end tell
	return out
end pressIt
