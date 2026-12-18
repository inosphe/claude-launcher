// The Ulanzi Studio side of the plugin: its WebSocket protocol, as the
// official SDK's common-node/ulanziApi.js speaks it (Ulanzi JS Plugin
// Development Protocol V2.1.2). Studio starts the main service as
// `node app.js <address> <port> <language>`.
"use strict";

const EventEmitter = require("events");
const { WsClient } = require("./ws");

class UlanziHost extends EventEmitter {
  constructor(uuid, argv = process.argv.slice(2)) {
    super();
    const [address, port, language] = argv;
    this.uuid = uuid;
    this.address = address || "127.0.0.1";
    this.port = Number(port || 3906);
    this.language = language || "en";
    this.key = "";
    this.actionid = "";
    this.ws = null;
    this._retry = 0;
    this._stopped = false;
  }

  static encodeContext(m) { return `${m.uuid}___${m.key}___${m.actionid}`; }
  static decodeContext(ctx) {
    const [uuid, key, actionid] = String(ctx).split("___");
    return { uuid, key, actionid };
  }

  connect() {
    const ws = new WsClient(`ws://${this.address}:${this.port}`);
    this.ws = ws;
    ws.on("open", () => {
      this._retry = 0;
      ws.send(JSON.stringify({ code: 0, cmd: "connected", uuid: this.uuid }));
      this.emit("connected");
    });
    ws.on("message", (raw) => this._message(raw));
    ws.on("error", (err) => this.emit("wserror", err));
    ws.on("close", () => {
      this.emit("disconnected");
      if (this._stopped) return;
      const wait = Math.min(30000, 1000 * 2 ** this._retry++);
      setTimeout(() => this.connect(), wait);
    });
    ws.connect();
    return this;
  }

  stop() { this._stopped = true; if (this.ws) this.ws.close(); }

  _message(raw) {
    let data;
    try { data = JSON.parse(raw); } catch { return; }
    if (!data || (typeof data.code !== "undefined" && data.cmdType !== "REQUEST")) return;
    if (!this.key && data.uuid === this.uuid && data.key) this.key = data.key;
    if (!this.actionid && data.uuid === this.uuid && data.actionid) this.actionid = data.actionid;
    // The main service acknowledges every request (as the SDK does).
    this.send(data.cmd, { code: 0, ...data });
    if (data.cmd === "clear") {
      for (const item of data.param || []) item.context = UlanziHost.encodeContext(item);
    } else {
      data.context = UlanziHost.encodeContext(data);
    }
    this.emit(data.cmd, data);
  }

  send(cmd, params) {
    if (!this.ws) return false;
    return this.ws.send(JSON.stringify({
      cmd, uuid: this.uuid, key: this.key, actionid: this.actionid, ...params,
    }));
  }

  /* The key's text over the manifest's state image `state`. */
  setText(context, text, state = 0) {
    const { uuid, key, actionid } = UlanziHost.decodeContext(context);
    return this.send("state", {
      param: { statelist: [{ uuid, key, actionid, type: 0, state,
        textData: text || "", showtext: !!text }] },
    });
  }

  /* The key's whole face as an image (a data: URL), no host-drawn text. */
  setImage(context, dataUrl) {
    const { uuid, key, actionid } = UlanziHost.decodeContext(context);
    return this.send("state", {
      param: { statelist: [{ uuid, key, actionid, type: 1, data: dataUrl,
        textData: "", showtext: false }] },
    });
  }

  openUrl(url) { return this.send("openurl", { url, local: false, param: null }); }
  toast(msg) { return this.send("toast", { msg }); }
  showAlert(context) {
    const { uuid, key, actionid } = UlanziHost.decodeContext(context);
    return this.send("showAlert", { uuid, key, actionid });
  }
  log(message, level = "info") { return this.send("logMessage", { message, level }); }
  setGlobalSettings(settings) { return this.send("setGlobalSettings", { settings }); }
  getGlobalSettings() { return this.send("getGlobalSettings", {}); }
}

module.exports = { UlanziHost };
