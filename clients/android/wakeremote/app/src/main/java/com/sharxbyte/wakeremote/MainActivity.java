package com.sharxbyte.wakeremote;

import android.app.Activity;
import android.app.AlertDialog;
import android.content.Intent;
import android.content.res.ColorStateList;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.text.InputType;
import android.view.View;
import android.widget.Button;
import android.widget.EditText;
import android.widget.TextView;
import android.widget.Toast;

import com.google.zxing.integration.android.IntentIntegrator;
import com.google.zxing.integration.android.IntentResult;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.IOException;
import java.text.DateFormat;
import java.util.Date;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

public class MainActivity extends Activity {
    private static final String TEAMVIEWER_PKG = "com.teamviewer.teamviewer.market.mobile";
    private static final String TAILSCALE_PKG = "com.tailscale.ipn";
    private static final long POLL_MS = 5000;

    private final ExecutorService io = Executors.newSingleThreadExecutor();
    private final Handler ui = new Handler(Looper.getMainLooper());
    private final Runnable pollTask = this::poll;

    private Pairing pairing;
    private boolean resumed, busy;

    private View dotHost, dotNet, dotTv;
    private TextView txtHost, txtNet, txtTv, txtMsg, txtLast, txtTarget;
    private Button btnWake, btnOpenTv, btnCloseTv, btnTailscale;

    @Override
    protected void onCreate(Bundle state) {
        super.onCreate(state);
        setContentView(R.layout.activity_main);
        dotHost = findViewById(R.id.dotHost);
        dotNet = findViewById(R.id.dotNet);
        dotTv = findViewById(R.id.dotTv);
        txtHost = findViewById(R.id.txtHost);
        txtNet = findViewById(R.id.txtNet);
        txtTv = findViewById(R.id.txtTv);
        txtMsg = findViewById(R.id.txtMsg);
        txtLast = findViewById(R.id.txtLast);
        txtTarget = findViewById(R.id.txtTarget);
        btnWake = findViewById(R.id.btnWake);
        btnOpenTv = findViewById(R.id.btnOpenTv);
        btnTailscale = findViewById(R.id.btnTailscale);
        btnCloseTv = findViewById(R.id.btnCloseTv);

        btnWake.setOnClickListener(v -> wake());
        btnCloseTv.setOnClickListener(v -> new AlertDialog.Builder(this)
                .setTitle("Close TeamViewer on the PC?")
                .setMessage("Any remote session in progress will end. The TeamViewer service keeps running, so waking it again is quick.")
                .setPositiveButton("Close it", (d, w) -> closeTv())
                .setNegativeButton("Cancel", null)
                .show());
        btnOpenTv.setOnClickListener(v -> launch(TEAMVIEWER_PKG, "TeamViewer"));
        btnTailscale.setOnClickListener(v -> launch(TAILSCALE_PKG, "Tailscale"));
        findViewById(R.id.btnSettings).setOnClickListener(v -> showPairingMenu());

        pairing = PairingStore.load(this);
        showTarget();
        if (pairing == null) showPairingMenu();
    }

    @Override
    protected void onResume() {
        super.onResume();
        resumed = true;
        poll();
    }

    @Override
    protected void onPause() {
        super.onPause();
        resumed = false;                       // no background polling: zero battery use when closed
        ui.removeCallbacks(pollTask);
    }

    @Override
    protected void onDestroy() {
        super.onDestroy();
        io.shutdownNow();
    }

    // ------------------------------------------------------------------ status

    private void poll() {
        ui.removeCallbacks(pollTask);
        if (!resumed || pairing == null) return;
        if (busy) { ui.postDelayed(pollTask, POLL_MS); return; }
        final WakeClient client = new WakeClient(pairing);
        io.execute(() -> {
            JSONObject st = null;
            Exception err = null;
            try { st = client.status(); } catch (Exception e) { err = e; }
            final JSONObject s = st; final Exception e = err;
            ui.post(() -> {
                if (!busy) render(s, e, null);
                if (resumed) ui.postDelayed(pollTask, POLL_MS);
            });
        });
    }

    private void wake() {
        if (pairing == null) { showPairingMenu(); return; }
        if (busy) return;
        busy = true;
        btnWake.setEnabled(false);
        setDot(dotTv, R.color.busy);
        txtTv.setText("Starting TeamViewer…");
        txtMsg.setText("");
        final WakeClient client = new WakeClient(pairing);
        io.execute(() -> {
            JSONObject st = null;
            Exception err = null;
            try { st = client.wake(); } catch (Exception e) { err = e; }
            final JSONObject s = st; final Exception e = err;
            ui.post(() -> {
                busy = false;
                btnWake.setEnabled(true);
                render(s, e, "wake");
            });
        });
    }

    private void closeTv() {
        if (pairing == null || busy) return;
        busy = true;
        btnWake.setEnabled(false);
        btnCloseTv.setEnabled(false);
        setDot(dotTv, R.color.busy);
        txtTv.setText("Closing TeamViewer…");
        final WakeClient client = new WakeClient(pairing);
        io.execute(() -> {
            JSONObject st = null;
            Exception err = null;
            try { st = client.close(); } catch (Exception e) { err = e; }
            final JSONObject s = st; final Exception e = err;
            ui.post(() -> {
                busy = false;
                btnWake.setEnabled(true);
                btnCloseTv.setEnabled(true);
                render(s, e, "close");
            });
        });
    }

    private void render(JSONObject st, Exception err, String action) {
        btnTailscale.setVisibility(View.GONE);
        btnCloseTv.setVisibility(View.GONE);
        if (err != null) {
            setDot(dotHost, R.color.unknown); setDot(dotNet, R.color.unknown); setDot(dotTv, R.color.unknown);
            txtHost.setText("PC online");
            txtNet.setText("PC internet");
            txtTv.setText("TeamViewer running");
            btnOpenTv.setVisibility(View.GONE);
            if (err instanceof WakeClient.HttpError) {
                int code = ((WakeClient.HttpError) err).code;
                setDot(dotHost, R.color.ok);
                txtHost.setText("PC online");
                if (code == 401) txtMsg.setText("The PC rejected this phone's key. It may have been revoked, or the phone's clock is off. Re-pair if needed.");
                else if (code == 429) txtMsg.setText("Too many attempts. The PC is temporarily refusing this device; try again in a few minutes.");
                else txtMsg.setText("The PC answered with an error (" + code + ").");
            } else if (err instanceof IOException) {
                setDot(dotHost, R.color.bad);
                txtHost.setText("PC unreachable");
                txtMsg.setText("Can't reach the PC. Check that Tailscale is connected on this phone. If it is, the PC may be off, asleep or offline.");
                btnTailscale.setVisibility(isInstalled(TAILSCALE_PKG) ? View.VISIBLE : View.GONE);
            } else {
                txtMsg.setText("Unexpected reply from the PC.");
            }
            return;
        }

        boolean net = st.optBoolean("internet", false);
        JSONObject tv = st.optJSONObject("teamviewer");
        boolean installed = tv != null && tv.optBoolean("installed", true);
        boolean app = tv != null && tv.optBoolean("app", false);
        String svc = tv != null ? tv.optString("service", "missing") : "missing";

        setDot(dotHost, R.color.ok);
        txtHost.setText("PC online");
        setDot(dotNet, net ? R.color.ok : R.color.bad);
        txtNet.setText(net ? "PC has internet" : "PC has no internet");
        if (!installed) {
            setDot(dotTv, R.color.bad); txtTv.setText("TeamViewer not installed");
        } else if (app && "running".equals(svc)) {
            setDot(dotTv, R.color.ok); txtTv.setText("TeamViewer running");
        } else if (app) {
            setDot(dotTv, R.color.busy); txtTv.setText("TeamViewer open (service " + svc + ")");
        } else {
            setDot(dotTv, R.color.unknown); txtTv.setText("TeamViewer closed");
        }

        boolean ready = net && app && "running".equals(svc);
        JSONArray errors = st.optJSONArray("errors");
        if (errors != null && errors.length() > 0) {
            StringBuilder sb = new StringBuilder();
            for (int i = 0; i < errors.length(); i++) sb.append("• ").append(errors.optString(i)).append('\n');
            txtMsg.setText(sb.toString().trim());
        } else if (ready) {
            txtMsg.setText("wake".equals(action) ? "TeamViewer is up. The PC is ready for remote access." : "Ready for remote access.");
        } else if (!net) {
            txtMsg.setText("The PC is on but has no internet, so TeamViewer can't connect.");
        } else if ("close".equals(action)) {
            txtMsg.setText("TeamViewer is closed on the PC.");
        } else {
            txtMsg.setText("Tap the button to start TeamViewer on the PC.");
        }
        btnOpenTv.setVisibility(ready && isInstalled(TEAMVIEWER_PKG) ? View.VISIBLE : View.GONE);
        btnCloseTv.setVisibility(app ? View.VISIBLE : View.GONE);
        txtLast.setText("Last checked " + DateFormat.getTimeInstance(DateFormat.MEDIUM).format(new Date()));
    }

    private void setDot(View dot, int colorRes) {
        dot.setBackgroundTintList(ColorStateList.valueOf(getColor(colorRes)));
    }

    // ------------------------------------------------------------------ pairing

    private void showTarget() {
        txtTarget.setText(pairing == null ? "Not paired. Tap Pair." : "Paired with " + pairing.host + " as \"" + pairing.device + "\"");
        btnWake.setEnabled(pairing != null);
    }

    private void showPairingMenu() {
        String[] items = pairing == null
                ? new String[]{"Scan pairing QR code", "Paste pairing code"}
                : new String[]{"Scan pairing QR code", "Paste pairing code", "Add widget to home screen", "Forget this pairing"};
        new AlertDialog.Builder(this)
                .setTitle("Pair with the PC")
                .setItems(items, (d, which) -> {
                    if (which == 0) scan();
                    else if (which == 1) pasteDialog();
                    else if (which == 2) pinWidget();
                    else confirmForget();
                })
                .show();
    }

    private void pinWidget() {
        android.appwidget.AppWidgetManager m = getSystemService(android.appwidget.AppWidgetManager.class);
        if (m != null && m.isRequestPinAppWidgetSupported()) {
            m.requestPinAppWidget(new android.content.ComponentName(this, WakeWidget.class), null, null);
        } else {
            Toast.makeText(this, "Long-press the home screen → Widgets → WakeRemote", Toast.LENGTH_LONG).show();
        }
    }

    private void scan() {
        IntentIntegrator ii = new IntentIntegrator(this);
        ii.setDesiredBarcodeFormats(IntentIntegrator.QR_CODE);
        ii.setPrompt("Scan the QR code printed by add-device --qr on the PC");
        ii.setBeepEnabled(false);
        ii.setOrientationLocked(false);
        ii.initiateScan();
    }

    @Override
    protected void onActivityResult(int requestCode, int resultCode, Intent data) {
        IntentResult r = IntentIntegrator.parseActivityResult(requestCode, resultCode, data);
        if (r != null) {
            if (r.getContents() != null) applyPairing(r.getContents());
            return;
        }
        super.onActivityResult(requestCode, resultCode, data);
    }

    private void pasteDialog() {
        final EditText input = new EditText(this);
        input.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_FLAG_MULTI_LINE | InputType.TYPE_TEXT_VARIATION_VISIBLE_PASSWORD);
        input.setHint("{\"device\":…,\"key\":…,\"host\":…}");
        new AlertDialog.Builder(this)
                .setTitle("Paste pairing code")
                .setView(input)
                .setPositiveButton("Pair", (d, w) -> applyPairing(input.getText().toString()))
                .setNegativeButton("Cancel", null)
                .show();
    }

    private void applyPairing(String text) {
        try {
            Pairing p = Pairing.parse(text);
            PairingStore.save(this, p);
            pairing = p;
            showTarget();
            Toast.makeText(this, "Paired with " + p.host, Toast.LENGTH_SHORT).show();
            poll();
        } catch (IllegalArgumentException e) {
            new AlertDialog.Builder(this).setTitle("Pairing failed").setMessage(e.getMessage())
                    .setPositiveButton("OK", null).show();
        } catch (Exception e) {
            new AlertDialog.Builder(this).setTitle("Pairing failed")
                    .setMessage("Couldn't store the key securely on this phone.").setPositiveButton("OK", null).show();
        }
    }

    private void confirmForget() {
        new AlertDialog.Builder(this)
                .setTitle("Forget pairing?")
                .setMessage("The key is deleted from this phone. Also revoke it on the PC:\nwake_agent.py revoke-device " + pairing.device)
                .setPositiveButton("Forget", (d, w) -> {
                    PairingStore.clear(this);
                    pairing = null;
                    showTarget();
                    render(null, new IOException("unpaired"), null);
                    txtMsg.setText("");
                })
                .setNegativeButton("Cancel", null)
                .show();
    }

    // ------------------------------------------------------------------ helpers

    private boolean isInstalled(String pkg) {
        return getPackageManager().getLaunchIntentForPackage(pkg) != null;
    }

    private void launch(String pkg, String name) {
        Intent i = getPackageManager().getLaunchIntentForPackage(pkg);
        if (i != null) startActivity(i);
        else Toast.makeText(this, name + " isn't installed on this phone", Toast.LENGTH_SHORT).show();
    }
}
