# Remote access with Cloudflare Tunnel

The box makes an outbound connection to Cloudflare, so nothing is opened on the
router and it works behind any broadband router.

## On the box

`provision/install.sh --cloudflared` installs the `cloudflared` package from
Cloudflare's apt repository. Then:

1. In the Cloudflare dashboard (Zero Trust > Networks > Tunnels) create a tunnel and
   copy its install command. Run it on the box: `sudo cloudflared service install <token>`.
   The token is a credential: paste it yourself; don't commit it anywhere.
2. Add two public hostnames to the tunnel:
   - `sonspotplay-ssh.<your-domain>` -> `ssh://localhost:22`
   - `sonspotplay.<your-domain>` -> `http://localhost:8097`
3. Zero Trust > Access > Applications: add a self-hosted application covering both
   hostnames, with a policy that allows only your email address (one-time PIN).
   Without this the status page would be public.
4. Make cloudflared itself refuse anything Access didn't sign, so a later mistake
   in the Access app fails closed:
   - **Remote-managed tunnel** (the dashboard route): edit each published
     application route, open *Additional application settings > Access*, turn on
     *Protect with Access* and pick the application from step 3.
   - **Locally managed tunnel**: add the `originRequest.access` block shown in
     `config.yml.example`.
5. Check it from a private browser window, or from any machine:

   ```bash
   curl -sI https://sonspotplay.<your-domain>/status.json | head -1
   ```

   It must answer with a redirect (302) to `<team-name>.cloudflareaccess.com`, never
   `200`.

As a last line of defence, the bridge refuses any request that came through the
tunnel without Cloudflare Access's signature header (it logs `Blocked tunnelled
request … without Cloudflare Access`). That only catches a missing Access app; the
real check is step 4.

## On your laptop

Install cloudflared, then add to `~/.ssh/config`:

```
Host sonspotplay
  HostName sonspotplay-ssh.<your-domain>
  User <your-user-on-the-box>
  ProxyCommand cloudflared access ssh --hostname %h
```

`ssh sonspotplay` opens a browser for the Access login the first time.
The status page is at `https://sonspotplay.<your-domain>/` (and `/status.json`).

## Debug kit (once logged in)

```
sonspotplay-switch status             # which engine is running
journalctl -u sonspotplay -u soloist -n 200 --no-pager
sudo sonspotplay-report               # one file with all logs; then scp it off
curl -s localhost:8097/diagnostics.txt
curl -s localhost:8097/status.json | python3 -m json.tool
sudo soloist-update status            # build version, days left, update failures
sudo soloist-update force|rollback    # new build / previous build
sudo sonspotplay-switch spotconnect   # fallback engine if Soloist breaks
```
