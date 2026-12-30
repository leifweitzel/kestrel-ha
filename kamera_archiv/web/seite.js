const $ = (id) => document.getElementById(id);
const neu = (art, klasse, text) => Object.assign(document.createElement(art), { className: klasse || "", textContent: text || "" });
const mmss = (s) => `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
const nurGesichert = location.pathname === "/gesichert";
// iPads geben sich als Mac aus
const apfel = /iPhone|iPad/.test(navigator.userAgent) || (/Macintosh/.test(navigator.userAgent) && navigator.maxTouchPoints > 1);
const KURZBEFEHL = "Kameraclip sichern";
let gezeigt = "";
let tage;

async function status() {
  try {
    const s = await (await fetch("/api/status")).json();
    $("anmeldung").hidden = s.angemeldet;
    $("archiv").hidden = !s.angemeldet;
    if (!s.passwort) $("hinweis").textContent = "Bitte zuerst in Home Assistant in den Optionen der App ein Passwort setzen.";
    tage = s.tage;
    $("zustand").textContent = "";
    return s.angemeldet;
  } catch {
    $("zustand").textContent = "Keine Verbindung";
    return false;
  }
}

function speichern(c) {
  const box = neu("div", "speichern");
  const laden = neu("a", "knopf", "Herunterladen");
  const fotos = neu("a", "knopf", "In Fotos sichern");
  box.append(...(apfel ? [fotos] : []), laden);
  // der Link gilt zwei Stunden, darum nach dem Zurückkommen erneuern
  box.erneuern = async () => {
    const a = await fetch(`/api/clip/${c.id}/link`).catch(() => null);
    if (!a?.ok) return;
    laden.href = (await a.json()).link;
    fotos.href = `shortcuts://run-shortcut?name=${encodeURIComponent(KURZBEFEHL)}&input=text&text=${encodeURIComponent(laden.href)}`;
  };
  box.erneuern();
  if (apfel) {
    const hilfe = neu("details", "leise");
    const schritte = neu("ol");
    for (const s of [
      "Die App „Kurzbefehle“ öffnen und mit + einen neuen Kurzbefehl anlegen.",
      "Aktion „Inhalte von URL abrufen“ hinzufügen. Auf das Feld „URL“ tippen und als Variable „Kurzbefehleingabe“ wählen.",
      "Darunter die Aktion „In Fotoalbum sichern“ hinzufügen.",
      `Den Kurzbefehl genau so nennen: ${KURZBEFEHL}`,
      "Beim ersten Mal die Fragen nach Netzwerk und Fotos erlauben.",
    ]) schritte.append(neu("li", "", s));
    hilfe.append(neu("summary", "", "„In Fotos sichern“ einmal einrichten"), schritte,
      neu("p", "", "Ohne Kurzbefehl: Herunterladen, die Datei öffnen, dann Teilen und „Video sichern“."));
    box.append(hilfe);
  }
  return box;
}

function eintrag(c, mitTag) {
  const li = neu("li", "clip");
  const kopf = neu("button", "kopf");
  kopf.setAttribute("aria-expanded", "false");
  const bild = neu("img");
  bild.loading = "lazy"; bild.alt = ""; bild.src = `/clip/${c.id}.jpg`;
  const text = neu("span");
  const zeit = c.start.slice(11, 16) + " Uhr";
  const tag = mitTag ? new Date(c.start).toLocaleDateString("de-DE", { weekday: "short", day: "numeric", month: "numeric" }) + ", " : "";
  text.append(neu("strong", "", tag + zeit), neu("span", "leise", ` ${mmss(c.dauer)}`));
  const auszug = { neu: "Wird geprüft …", aussortiert: "Kein Mensch erkannt", wartet: "Mitschrift folgt nachts", fehler: "Mitschrift fehlgeschlagen", ohne: c.ton ? "" : "Ohne Ton" }[c.status]
    ?? (c.text.map((t) => t[1]).join(" ") || "Nichts gesprochen");
  text.append(neu("span", "auszug leise", auszug));
  kopf.append(bild, text);
  const sichern = neu("label", "sichern");
  const haken = neu("input");
  haken.type = "checkbox"; haken.checked = Boolean(c.gesichert);
  haken.setAttribute("aria-label", `Aufnahme von ${zeit} sichern, nicht nach ${tage} Tagen löschen`);
  const wort = neu("span", "", haken.checked ? "Gesichert" : "Sichern");
  haken.onchange = async () => {
    const alt = Date.now() - new Date(c.start) > tage * 86400000;
    if (!haken.checked && alt && !confirm(`Diese Aufnahme ist älter als ${tage} Tage und wird ohne Haken in der nächsten halben Stunde gelöscht. Haken trotzdem entfernen?`)) {
      haken.checked = true;
      return;
    }
    haken.disabled = true;
    const a = await fetch(`/api/clip/${c.id}`, { method: "POST", body: JSON.stringify({ gesichert: haken.checked }) }).catch(() => null);
    haken.disabled = false;
    if (a?.ok) c.gesichert = haken.checked;
    else {
      haken.checked = Boolean(c.gesichert);
      alert("Das hat nicht geklappt. Bitte noch einmal versuchen.");
    }
    wort.textContent = haken.checked ? "Gesichert" : "Sichern";
  };
  sichern.append(haken, wort);
  const zeile = neu("div", "zeile");
  zeile.append(kopf, sichern);
  li.append(zeile);
  kopf.onclick = () => {
    const offen = li.querySelector(".inhalt");
    kopf.setAttribute("aria-expanded", String(!offen));
    if (offen) return offen.remove();
    const inhalt = neu("div", "inhalt");
    const film = neu("video");
    Object.assign(film, { controls: true, playsInline: true, autoplay: true, src: `/clip/${c.id}.mp4` });
    inhalt.append(film, speichern(c));
    for (const [s, t] of c.text) {
      const satz = neu("button", "satz");
      satz.append(neu("span", "", mmss(s)), neu("span", "", t));
      satz.onclick = () => { film.currentTime = s; film.play(); };
      inhalt.append(satz);
    }
    const weg = neu("button", "weg", "Aufnahme löschen");
    weg.onclick = async () => {
      if (confirm(`${c.gesichert ? "Diese Aufnahme ist gesichert. " : ""}Aufnahme von ${zeit} endgültig löschen?`) && (await fetch(`/api/clip/${c.id}`, { method: "DELETE" })).ok) li.remove();
    };
    inhalt.append(weg);
    li.append(inhalt);
  };
  return li;
}

async function lade(leise) {
  const q = $("suche").value.trim();
  const antwort = await fetch(`/api/clips?${new URLSearchParams({ tag: $("tag").value, q, ...($("alle").checked ? { alle: 1 } : {}), ...(nurGesichert ? { gesichert: 1 } : {}) })}`);
  if (!antwort.ok) return status();
  const d = await antwort.json();
  const stand = JSON.stringify(d);
  // offene Aufnahme nicht unter den Fingern austauschen
  if (leise && (stand === gezeigt || document.querySelector(".inhalt"))) return;
  gezeigt = stand;
  const vorher = $("tag").value;
  $("tag").replaceChildren(...d.tage.map((t) => new Option(new Date(t + "T12:00").toLocaleDateString("de-DE", { weekday: "long", day: "numeric", month: "long" }), t)));
  $("tag").value = d.tag || vorher;
  $("tag").hidden = nurGesichert || !d.tage.length;
  $("liste").replaceChildren(...d.clips.map((c) => eintrag(c, !d.tag)));
  $("mehr").hidden = !d.aussortiert;
  $("mehrtext").textContent = `${d.aussortiert} ohne Menschen auch zeigen`;
  $("leer").hidden = d.clips.length > 0;
  $("leer").textContent = q ? "Dazu wurde nichts gefunden." : nurGesichert ? "Noch nichts gesichert. Setze bei einer Aufnahme den Haken „Sichern“, dann bleibt sie hier." : d.aussortiert ? "Keine Aufnahmen mit Menschen." : "Noch keine Aufnahmen.";
}

$("anmeldung").onsubmit = async (e) => {
  e.preventDefault();
  const a = await fetch("/api/anmelden", { method: "POST", body: JSON.stringify({ passwort: $("passwort").value }) });
  if (!a.ok) return ($("hinweis").textContent = (await a.json()).fehler);
  $("passwort").value = $("hinweis").textContent = "";
  if (await status()) lade();
};
$("tag").onchange = () => { $("suche").value = ""; lade(); };
$("alle").onchange = () => lade();
for (const a of document.querySelectorAll("nav a")) if (a.pathname === location.pathname) a.setAttribute("aria-current", "page");
document.addEventListener("visibilitychange", () => { if (!document.hidden) document.querySelectorAll(".speichern").forEach((b) => b.erneuern()); });
let warte;
$("suche").oninput = () => { clearTimeout(warte); warte = setTimeout(lade, 300); };
setInterval(async () => { if (!document.hidden && (await status())) lade(true); }, 10000);
status().then((drin) => drin && lade());
