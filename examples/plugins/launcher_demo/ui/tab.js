const status = document.getElementById("status");
const show = text => { status.textContent = text; };

async function load() {
  const data = await edl.call("load");
  const select = document.getElementById("cmdr");
  data.commanders.forEach(name => select.add(new Option(name, name)));
  document.getElementById("note").value = data.note;
  if (!data.commanders.length) show("No Raven Colonial commanders are set up.");
}

document.getElementById("save").addEventListener("click", async () => {
  try {
    await edl.call("save", document.getElementById("note").value);
    show("Saved.");
  } catch (err) { show(err.message); }
});

document.getElementById("link").addEventListener("click", async () => {
  try {
    show(await edl.call("link", {
      build: document.getElementById("build").value,
      commander: document.getElementById("cmdr").value
    }));
  } catch (err) { show(err.message); }
});

load().catch(err => show(err.message));
