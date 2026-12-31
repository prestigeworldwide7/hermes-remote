-- ax_dump.applescript
--
-- Read-only dump of every SecurityAgent window: buttons, enabled state, text.
-- Used as evidence that a refusal actually dismissed the alert.
on run argv
	set out to ""
	tell application "System Events"
		set p to missing value
		try
			set p to first process whose name is "SecurityAgent"
		end try
		if p is missing value then return "NO_SECURITY_AGENT"
		tell p
			set winCount to 0
			try
				set winCount to count of windows
			end try
			repeat with wi from 1 to winCount
				set out to out & "WINDOW " & wi & linefeed
				try
					set out to out & "  title=" & (title of window wi as text) & linefeed
				end try
				set btnNames to {}
				set btnLive to {}
				try
					set btnNames to name of every button of window wi
					set btnLive to enabled of every button of window wi
				end try
				set i to 0
				repeat with nm in btnNames
					set i to i + 1
					set nmText to (nm as text)
					if nmText is "missing value" then set nmText to ""
					if nmText is not "" then
						set live to "?"
						try
							set live to (enabled of button i of window wi) as text
						end try
						set out to out & "  BTN " & i & " " & nmText & " enabled=" & live & linefeed
					end if
				end repeat
				set txt to ""
				try
					repeat with t in (every static text of window wi)
						try
							set txt to txt & (value of t as text) & " "
						end try
					end repeat
				end try
				set out to out & "  TXT " & txt & linefeed
			end repeat
		end tell
	end tell
	return out
end run
