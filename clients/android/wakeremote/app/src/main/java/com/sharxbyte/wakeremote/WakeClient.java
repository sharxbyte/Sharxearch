package com.sharxbyte.wakeremote;

import org.json.JSONException;
import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.security.SecureRandom;

/** Talks to the PC's wake agent: GET /v1/remote/status and POST /v1/remote/wake, both HMAC-signed. */
final class WakeClient {
    static final class HttpError extends IOException {
        final int code;
        HttpError(int code) { super("HTTP " + code); this.code = code; }
    }

    private static final SecureRandom RNG = new SecureRandom();
    private final Pairing p;

    WakeClient(Pairing p) { this.p = p; }

    JSONObject status() throws IOException, JSONException { return call("GET", "/v1/remote/status", 5000); }

    JSONObject wake() throws IOException, JSONException { return call("POST", "/v1/remote/wake", 30000); }

    JSONObject close() throws IOException, JSONException { return call("POST", "/v1/remote/close", 20000); }

    private JSONObject call(String method, String path, int readTimeoutMs) throws IOException, JSONException {
        String ts = Long.toString(System.currentTimeMillis() / 1000L);
        byte[] n = new byte[16];
        RNG.nextBytes(n);
        String nonce = Signer.hex(n);
        HttpURLConnection c = (HttpURLConnection) new URL("http://" + p.host + ":" + p.port + path).openConnection();
        try {
            c.setRequestMethod(method);
            c.setConnectTimeout(4000);
            c.setReadTimeout(readTimeoutMs);
            c.setUseCaches(false);
            c.setInstanceFollowRedirects(false);
            c.setRequestProperty("X-Sharxearch-Device", p.device);
            c.setRequestProperty("X-Sharxearch-Ts", ts);
            c.setRequestProperty("X-Sharxearch-Nonce", nonce);
            c.setRequestProperty("X-Sharxearch-Sig", Signer.sign(p.key, method, path, ts, nonce, p.device));
            if ("POST".equals(method)) {
                c.setDoOutput(true);
                c.setFixedLengthStreamingMode(0);   // the agent rejects any request body
                c.getOutputStream().close();
            }
            int code = c.getResponseCode();
            if (code != 200) throw new HttpError(code);
            try (InputStream in = c.getInputStream()) {
                ByteArrayOutputStream buf = new ByteArrayOutputStream();
                byte[] b = new byte[4096];
                for (int r; (r = in.read(b)) > 0 && buf.size() < 65536; ) buf.write(b, 0, r);
                return new JSONObject(buf.toString(StandardCharsets.UTF_8.name()));
            }
        } finally {
            c.disconnect();
        }
    }
}
