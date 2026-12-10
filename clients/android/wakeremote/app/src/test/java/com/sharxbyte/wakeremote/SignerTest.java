package com.sharxbyte.wakeremote;

import static org.junit.Assert.assertEquals;

import org.junit.Test;

/** The expected value was produced by the Python agent's sign(); if these diverge, the agent rejects every request. */
public class SignerTest {
    @Test
    public void matchesPythonAgent() {
        String sig = Signer.sign("AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8", "POST", "/v1/remote/wake",
                "1764500000", "00112233445566778899aabbccddeeff", "pixel-remote");
        assertEquals("b8cb02b030de3402a060eb8a7f07ebeb3565dbc506a978e09bde14c262f6ac20", sig);
    }

    @Test
    public void methodIsUppercased() {
        assertEquals(Signer.canonical("post", "/p", "1", "n", "d"), "POST\n/p\n1\nn\nd");
    }
}
