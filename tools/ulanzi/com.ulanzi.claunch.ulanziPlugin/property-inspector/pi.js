// The settings page of one key (Property Inspector). Ulanzi Studio opens it
// with ?address=&port= and relays its messages to the main service; this is
// the PI half of the SDK's common-html/ulanziApi.js, for one select box.
"use strict";
(function () {
  const q = new URLSearchParams(location.search);
  const uuid = document.body.dataset.uuid;
  const ws = new WebSocket(`ws://${q.get("address") || "127.0.0.1"}:${q.get("port") || 3906}`);
  let key = "";
  let actionid = "";
  const field = document.querySelector("select[name]");

  function send(cmd, params) {
    if (ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify({ cmd, uuid, key, actionid, ...params }));
    }
  }
  ws.onopen = () => ws.send(JSON.stringify({ code: 0, cmd: "connected", uuid }));
  ws.onmessage = (ev) => {
    let data;
    try { data = JSON.parse(ev.data); } catch { return; }
    if (!data || (typeof data.code !== "undefined" && data.cmdType !== "REQUEST")) return;
    if (data.uuid === uuid) {
      if (!key && data.key) key = data.key;
      if (!actionid && data.actionid) actionid = data.actionid;
    }
    if ((data.cmd === "add" || data.cmd === "paramfromapp") && data.param && field) {
      const v = data.param[field.name];
      if (typeof v === "string" && [...field.options].some((o) => o.value === v)) field.value = v;
    }
  };
  if (field) {
    field.addEventListener("change", () => send("paramfromplugin", { param: { [field.name]: field.value } }));
  }
})();
