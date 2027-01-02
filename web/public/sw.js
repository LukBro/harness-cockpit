// Service worker bez Cache API (HAR-325): nic nie jest przechowywane, wiec po wylogowaniu
// nie ma czego odczytac, a nowy front widac od razu po odswiezeniu.
const STRONA_OFFLINE = `<!doctype html>
<html lang="pl">
  <head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <meta name="color-scheme" content="light dark">
    <title>Harness Cockpit</title>
  </head>
  <body>
    <p>Kokpit jest niedostępny: brak połączenia z serwerem.</p>
  </body>
</html>`;

self.addEventListener("fetch", (event) => {
  const { request } = event;
  if (new URL(request.url).pathname.startsWith("/api/")) return;
  if (request.mode !== "navigate") return;
  // oryginalne zadanie, nie URL: przekierowanie /runy -> /runy/ musi przejsc do przegladarki
  // no-cache: bez tego heurystyczny cache HTTP podaje stara strone, gdy serwer nie dziala
  event.respondWith(
    fetch(request, { cache: "no-cache" }).catch(
      () =>
        new Response(STRONA_OFFLINE, {
          status: 503,
          headers: { "Content-Type": "text/html; charset=utf-8" },
        }),
    ),
  );
});
