package com.sharxbyte.wakeremote;

import java.nio.charset.StandardCharsets;
import java.security.GeneralSecurityException;
import java.util.Base64;
import java.util.Locale;

import javax.crypto.Mac;
import javax.crypto.spec.SecretKeySpec;

/** HMAC-SHA256 request signing, byte-for-byte identical to wake_agent.sign(). Pure JVM (unit-testable). */
public final class Signer {
    private Signer() {}

    static String canonical(String method, String path, String ts, String nonce, String device) {
        return method.toUpperCase(Locale.ROOT) + "\n" + path + "\n" + ts + "\n" + nonce + "\n" + device;
    }

    public static String sign(String keyB64Url, String method, String path, String ts, String nonce, String device) {
        try {
            byte[] key = Base64.getUrlDecoder().decode(keyB64Url);
            Mac mac = Mac.getInstance("HmacSHA256");
            mac.init(new SecretKeySpec(key, "HmacSHA256"));
            byte[] sig = mac.doFinal(canonical(method, path, ts, nonce, device).getBytes(StandardCharsets.UTF_8));
            return hex(sig);
        } catch (GeneralSecurityException e) {
            throw new IllegalStateException(e);
        }
    }

    static String hex(byte[] b) {
        StringBuilder sb = new StringBuilder(b.length * 2);
        for (byte x : b) sb.append(String.format(Locale.ROOT, "%02x", x));
        return sb.toString();
    }
}
