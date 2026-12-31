-- consent_find.applescript
--
-- Reports the on-screen macOS consent dialog so the panel can show it and
-- let the human answer it. Output is line-based and machine-readable:
--
--   HOST|<process name>
--   BTN|<index>|<name>|<x>|<y>|<w>|<h>      (AX position/size, screen points)
--   TXT|<prompt text>                      (last line; may contain spaces)
--
-- or one of two negative markers:
--
--   NONE       -- no consent dialog is up. This is the common case and
--                 must be FAST: the panel polls continuously, and a slow
--                 probe starves the frame feed.
--   ATTACHING  -- a host process HAS windows but the accessibility tree
--                 could not be read yet. The AX client needs a moment to
--                 attach to a freshly raised alert, and the read fails
--                 with "Can't get window 1 of process ... Invalid index"
--                 (-1719). The caller retries.
--
-- Why this exists at all
-- ---------------------
-- The cua-driver REFUSES every input path into a macOS consent dialog.
-- A pixel click comes back as `security_prompt_protected` ("that is a
-- system security or consent prompt, so nothing was sent"), and the
-- dialog's AX tree exposes no element tokens, so there is no AX route
-- either. The alert is a separate window (UserNotificationCenter) that
-- floats ABOVE the panel's own agent cursor overlay, which is why a tap
-- on it looked like it landed underneath it.
--
-- The one route that works is to ask System Events for the alert's own
-- buttons and press one BY NAME. Answering a consent prompt is the
-- user's decision, so the panel only ever does this for the HUMAN actor
-- (see consent.py) and never for the agent.
--
-- Why it walks every window
-- -------------------------
-- macOS keeps TWO windows for some consent dialogs: a disabled copy and
-- the live one. The keychain prompt is one of them -- window 1 lists the
-- same four buttons, all disabled -- and a click on a disabled button is
-- silently ignored. So this reports the window whose decision button is
-- actually ENABLED, and reads positions from that same window.
--
-- AppleScript rules this script depends on:
--   1. It MUST be wrapped in `tell application "System Events"`. Without
--      that wrapper, `process`/`window` do not resolve to System Events
--      classes and the script fails to COMPILE with
--      "Expected class name but found identifier" (-2741).
--   2. `on error` may sit inside a `repeat`, but a `try` nested inside a
--      `repeat` inside a `try` does not compile. Handlers stay flat.
--   3. Button names are read as a LIST: the first button of a consent
--      alert has no name, and a per-button name read aborts the loop.
--   4. `by` is a reserved word in AppleScript; do not use it as a name.
--   5. The wording is read as `every static text` and then each
--      element's `value` -- the form `value of every static text`
--      returns nothing for this alert.
on run argv
	tell application "System Events"
		set hosts to {"UserNotificationCenter", "CoreServicesUIAgent", "SecurityAgent"}
		repeat with h in hosts
			set p to missing value
			try
				set p to first process whose name is h
			end try
			if p is missing value then
				-- host not running at all
			else
				set winCount to 0
				tell p
					try
						set winCount to count of windows
					end try
				end tell
				if winCount is 0 then
					-- host is running with no windows: nothing to read
				else
					set found to my probeHost(p, h)
					if found is not "" then return found
					return "ATTACHING"
				end if
			end if
		end repeat
	end tell
	return "NONE"
end run

-- probeHost(p, hostName) -> the multi-line report, or "" if this host has
-- no live decision dialog.
on probeHost(p, hostName)
	set out to ""
	tell application "System Events"
		set winCount to 0
		tell p
			try
				set winCount to count of windows
			end try
		end tell
		repeat with wi from 1 to winCount
			set btnNames to {}
			set btnLive to {}
			tell p
				try
					set btnNames to name of every button of window wi
					set btnLive to enabled of every button of window wi
				end try
			end tell
			set joined to ""
			set liveDecision to false
			set i to 0
			repeat with nm in btnNames
				set i to i + 1
				set nmText to (nm as text)
				if nmText is "missing value" then set nmText to ""
				set joined to joined & nmText & "|"
				if nmText is not "" then
					try
						if (item i of btnLive) then
							if nmText contains "Allow" or nmText contains "Deny" or nmText contains "Not Now" or nmText is "Cancel" or nmText is "No" then set liveDecision to true
						end if
					end try
				end if
			end repeat
			if liveDecision then
				-- The window count tells the caller whether more than one copy
				-- of this alert is stacked up.
				set out to "HOST|" & (hostName as text) & "|" & winCount
				set i to 0
				repeat with nm in btnNames
					set i to i + 1
					set nmText to (nm as text)
					if nmText is "missing value" then set nmText to ""
					if nmText is not "" then
						set bx to 0
						set bTop to 0
						set bw to 0
						set bh to 0
						tell p
							try
								set btnPos to position of button i of window wi
								set bx to item 1 of btnPos
								set bTop to item 2 of btnPos
								set btnSize to size of button i of window wi
								set bw to item 1 of btnSize
								set bh to item 2 of btnSize
							end try
						end tell
						set out to out & linefeed & "BTN|" & i & "|" & nmText & "|" & bx & "|" & bTop & "|" & bw & "|" & bh
					end if
				end repeat
				set txt to ""
				tell p
					try
						repeat with t in (every static text of window wi)
							try
								set txt to txt & (value of t as text) & " "
							end try
						end repeat
					end try
				end tell
				set out to out & linefeed & "TXT|" & txt
				return out
			end if
		end repeat
	end tell
	return out
end probeHost
