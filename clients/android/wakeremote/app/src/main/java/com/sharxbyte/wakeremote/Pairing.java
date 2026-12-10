package com.sharxbyte.wakeremote;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

/** Connection details for one PC, from the payload printed by `wake_agent.py add-device ... --host ... --qr`. */
public final class Pairing {
    public final String host;
    public final int port;
    public final String device;
    public final String key;

    Pairing(String host, int port, String device, String key) {
        this.host = host;
        this.port = port;
        this.device = device;
        this.key = key;
    }

    /** Accepts the raw JSON or the QR form "sharxearch-pair:{...}". */
    public static Pairing parse(String text) throws IllegalArgumentException {
        String s = text == null ? "" : text.trim();
        if (s.startsWith("sharxearch-pair:")) s = s.substring("sharxearch-pair:".length());
        try {
            JSONObject o = new JSONObject(s);
            String host = o.optString("host", "").trim();
            String device = o.getString("device").trim();
            String key = o.getString("key").trim();
            int port = o.optInt("port", 38470);
            if (host.isEmpty()) throw new IllegalArgumentException("Pairing has no host. Re-issue it with --host.");
            if (!host.matches("[A-Za-z0-9.\\-]+")) throw new IllegalArgumentException("Invalid host");
            if (port < 1 || port > 65535) throw new IllegalArgumentException("Invalid port");
            if (key.length() < 40) throw new IllegalArgumentException("Invalid key");
            JSONArray scopes = o.optJSONArray("scopes");
            boolean remote = false;
            for (int i = 0; scopes != null && i < scopes.length(); i++) remote |= "remote".equals(scopes.optString(i));
            if (!remote) throw new IllegalArgumentException("This key isn't allowed to wake TeamViewer (needs --scope remote).");
            return new Pairing(host, port, device, key);
        } catch (JSONException e) {
            throw new IllegalArgumentException("Not a WakeRemote pairing code");
        }
    }

    String toJson() {
        try {
            return new JSONObject().put("host", host).put("port", port).put("device", device).put("key", key)
                    .put("scopes", new JSONArray().put("remote")).toString();
        } catch (JSONException e) {
            throw new IllegalStateException(e);
        }
    }
}
