# Private desktop access

Use Tailscale on both devices. Send `/remote` from the authorized Telegram DM. Open the single-use button within 90 seconds. `/remote stop` ends the session; handback alone does not.

The Mac launches foreground Tailscale Serve on HTTPS 8443 at the root, bound to the lifetime of a verified process. Never use --bg, Funnel, a public fallback or a global Serve reset. The existing 443 service stays intact. Browsers scope cookies to hosts rather than ports; keep every HTTPS service on this Mac’s MagicDNS name trusted. The panel binds only to loopback. Serve terminates TLS locally. Network membership alone does not authorize the desktop.

On failure check Tailscale connectivity, MagicDNS, HTTPS, and port conflicts. Confirm the Foreground route targets the panel, no Funnel is active on 8443, anonymous root returns 401, and /open matches the installed page. Stop must remove the route while retaining unrelated services. Do not export certificates, send master credentials over Serve, or log invitations.
