package com.sharxbyte.wakeremote;

import android.app.PendingIntent;
import android.appwidget.AppWidgetManager;
import android.appwidget.AppWidgetProvider;
import android.content.ComponentName;
import android.content.Context;
import android.content.Intent;
import android.widget.RemoteViews;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.IOException;
import java.text.DateFormat;
import java.util.Date;

/**
 * Home-screen widget: three status lights and a Wake button. It only touches the network when
 * tapped (tap the lights to refresh, the button to wake) - no periodic updates, no battery use.
 */
public class WakeWidget extends AppWidgetProvider {
    private static final String ACTION_REFRESH = "com.sharxbyte.wakeremote.widget.REFRESH";
    private static final String ACTION_WAKE = "com.sharxbyte.wakeremote.widget.WAKE";

    @Override
    public void onUpdate(Context ctx, AppWidgetManager mgr, int[] ids) {
        RemoteViews v = base(ctx);
        v.setTextViewText(R.id.wMsg, PairingStore.load(ctx) == null ? "Open the app to pair" : "Tap the lights to check");
        mgr.updateAppWidget(ids, v);
    }

    @Override
    public void onReceive(Context ctx, Intent intent) {
        super.onReceive(ctx, intent);
        final String action = intent.getAction();
        if (!ACTION_REFRESH.equals(action) && !ACTION_WAKE.equals(action)) return;
        final Context app = ctx.getApplicationContext();
        final boolean wake = ACTION_WAKE.equals(action);
        final PendingResult pending = goAsync();          // network off the main thread, ≤ ~30 s
        new Thread(() -> {
            try {
                Pairing p;
                try { p = PairingStore.load(app); } catch (Exception e) { p = null; }
                if (p == null) { push(app, msg(base(app), "Open the app to pair")); return; }
                RemoteViews busy = base(app);
                tint(busy, R.id.wDotTv, app.getColor(R.color.busy));
                busy.setTextViewText(R.id.wMsg, wake ? "Starting TeamViewer…" : "Checking…");
                push(app, busy);
                JSONObject st = null;
                Exception err = null;
                try { st = wake ? new WakeClient(p).wake() : new WakeClient(p).status(); }
                catch (Exception e) { err = e; }
                push(app, render(app, st, err));
            } finally {
                pending.finish();
            }
        }).start();
    }

    private static RemoteViews render(Context ctx, JSONObject st, Exception err) {
        RemoteViews v = base(ctx);
        int ok = ctx.getColor(R.color.ok), bad = ctx.getColor(R.color.bad), unk = ctx.getColor(R.color.unknown);
        String time = DateFormat.getTimeInstance(DateFormat.SHORT).format(new Date());
        if (err != null) {
            boolean reached = err instanceof WakeClient.HttpError;
            tint(v, R.id.wDotHost, reached ? ok : bad);
            tint(v, R.id.wDotNet, unk);
            tint(v, R.id.wDotTv, unk);
            String m = !reached ? "Unreachable: is Tailscale on?"
                    : ((WakeClient.HttpError) err).code == 401 ? "Key rejected: re-pair in the app" : "Error " + ((WakeClient.HttpError) err).code;
            return msg(v, m + " · " + time);
        }
        if (st == null) return msg(v, "Unexpected reply");
        boolean net = st.optBoolean("internet", false);
        JSONObject tv = st.optJSONObject("teamviewer");
        boolean appOpen = tv != null && tv.optBoolean("app", false);
        boolean svc = tv != null && "running".equals(tv.optString("service"));
        tint(v, R.id.wDotHost, ok);
        tint(v, R.id.wDotNet, net ? ok : bad);
        tint(v, R.id.wDotTv, appOpen && svc ? ok : appOpen ? ctx.getColor(R.color.busy) : unk);
        JSONArray errors = st.optJSONArray("errors");
        String m = errors != null && errors.length() > 0 ? errors.optString(0)
                : appOpen && svc && net ? "Ready for remote access" : !net ? "PC has no internet" : "TeamViewer closed";
        return msg(v, m + " · " + time);
    }

    private static RemoteViews base(Context ctx) {
        RemoteViews v = new RemoteViews(ctx.getPackageName(), R.layout.widget_wake);
        v.setOnClickPendingIntent(R.id.wLights, broadcast(ctx, ACTION_REFRESH, 1));
        v.setOnClickPendingIntent(R.id.wWake, broadcast(ctx, ACTION_WAKE, 2));
        Intent open = new Intent(ctx, MainActivity.class).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
        v.setOnClickPendingIntent(R.id.wTitle, PendingIntent.getActivity(ctx, 3, open,
                PendingIntent.FLAG_IMMUTABLE | PendingIntent.FLAG_UPDATE_CURRENT));
        return v;
    }

    private static PendingIntent broadcast(Context ctx, String action, int code) {
        Intent i = new Intent(ctx, WakeWidget.class).setAction(action);
        return PendingIntent.getBroadcast(ctx, code, i, PendingIntent.FLAG_IMMUTABLE | PendingIntent.FLAG_UPDATE_CURRENT);
    }

    private static void tint(RemoteViews v, int id, int color) { v.setInt(id, "setColorFilter", color); }

    private static RemoteViews msg(RemoteViews v, String text) { v.setTextViewText(R.id.wMsg, text); return v; }

    private static void push(Context ctx, RemoteViews v) {
        AppWidgetManager mgr = AppWidgetManager.getInstance(ctx);
        mgr.updateAppWidget(new ComponentName(ctx, WakeWidget.class), v);
    }
}
