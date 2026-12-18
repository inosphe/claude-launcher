/* Session work pane (claunch-7oy1d): the split pane that shows the virtual
   work-board groups related to this session, drawn by the same WorkboardPage
   instance code as #/work so the group headers, rows, flow canvases, detail
   panels and favorites are the same elements, not a second renderer.

   One instance per call like the other pane modules: the session screen and
   a canvas panel window of the same kind get separate views, polls and
   selections. */
function WorkPaneModule() {
  let view = null, el = null, host = null, name = "";

  function mount(target, session) {
    if (view && host === target && name === session && target.contains(el)) return;
    unmount();
    el = document.createElement("div");
    el.className = "work-pane-host";
    target.replaceChildren(el);
    host = target;
    name = session;
    view = globalThis.WorkboardPage
      && typeof globalThis.WorkboardPage.create === "function"
      ? globalThis.WorkboardPage.create({ host: el, session, pane: true })
      : null;
    if (view) view.open();
  }

  function unmount() {
    if (view) view.stop();
    view = null;
    if (el) el.remove();
    el = host = null;
    name = "";
  }

  return { mount, unmount, _view: () => view };
}
globalThis.WorkPane = WorkPaneModule();
globalThis.WorkPane.create = () => WorkPaneModule();
