// Service Worker para Lista de Presentes
//
// Servido na raiz (/serviceworker.js, pelo django-pwa) para controlar as
// páginas do app. Regra de cache:
// - Arquivos estáticos (/static/): servidos do cache e atualizados em segundo plano.
// - Páginas: sempre da rede. Sem conexão, mostra a página /offline/.
//   Páginas logadas, imagens e APIs NUNCA são guardadas no aparelho (celular
//   compartilhado não pode mostrar a lista de outra pessoa).
// - Formulários e ações (POST) não passam pelo cache: sem conexão, falham
//   no próprio navegador em vez de "confirmar" uma compra que não aconteceu.
const CACHE_VERSION = 'v2.1.0';
const CACHE_NAME = `lista-presentes-${CACHE_VERSION}`;
const PAGINA_OFFLINE = '/offline/';

const urlsToCache = [
  PAGINA_OFFLINE,
  '/static/manifest.json',
  '/static/icons/icon-192x192.svg',
  '/static/icons/icon-512x512.svg',
  '/static/icons/icon-192x192.png',
  '/static/icons/badge-96x96.png',
];

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME)
      .then((cache) => cache.addAll(urlsToCache))
      .then(() => self.skipWaiting())
      .catch((error) => console.error('[ServiceWorker] Erro na instalação:', error))
  );
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys()
      .then((nomes) => Promise.all(nomes.filter((n) => n !== CACHE_NAME).map((n) => caches.delete(n))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', (event) => {
  const { request } = event;
  if (request.method !== 'GET' || !request.url.startsWith(self.location.origin)) {
    return;  // POST, outros domínios: o navegador cuida, sem cache
  }
  const url = new URL(request.url);

  if (url.pathname.startsWith('/static/')) {
    // Estáticos: cache primeiro, atualizando em segundo plano
    event.respondWith(
      caches.open(CACHE_NAME).then((cache) =>
        cache.match(request).then((guardado) => {
          const daRede = fetch(request).then((resposta) => {
            if (resposta.ok) cache.put(request, resposta.clone());
            return resposta;
          }).catch(() => guardado);
          return guardado || daRede;
        })
      )
    );
    return;
  }

  if (request.mode === 'navigate') {
    // Páginas: só da rede; sem conexão, a página amigável de offline
    event.respondWith(
      fetch(request).catch(() => caches.match(PAGINA_OFFLINE).then((r) => r || new Response(
        'Você está sem conexão.', {status: 503, headers: {'Content-Type': 'text/plain; charset=utf-8'}}
      )))
    );
  }
  // Demais GETs (imagens, APIs): direto da rede, sem guardar
});

self.addEventListener('message', (event) => {
  if (event.data && event.data.type === 'SKIP_WAITING') {
    self.skipWaiting();
  }
  // Ao sair da conta: apaga tudo o que estiver guardado no aparelho
  if (event.data && event.data.type === 'LIMPAR_CACHE') {
    event.waitUntil(caches.keys().then((nomes) => Promise.all(nomes.map((n) => caches.delete(n)))));
  }
});

// Push Notifications
self.addEventListener('push', (event) => {
  let data = {
    title: 'Lista de Presentes',
    body: 'Você tem uma nova notificação!',
    icon: '/static/icons/icon-192x192.png',
    badge: '/static/icons/badge-96x96.png',
    url: '/notificacoes/',
  };

  if (event.data) {
    try {
      data = { ...data, ...event.data.json() };
    } catch (e) {
      data.body = event.data.text();
    }
  }

  const opcoes = {
    body: data.body,
    icon: data.icon,
    badge: data.badge,
    data: { url: data.url },
  };
  // Sem tag cada notificação aparece separada; com tag a nova substitui a anterior e toca de novo
  if (data.tag) {
    opcoes.tag = data.tag;
    opcoes.renotify = true;
  }

  event.waitUntil(self.registration.showNotification(data.title, opcoes));
});

self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  const url = event.notification.data?.url || '/notificacoes/';

  event.waitUntil(
    clients.matchAll({ type: 'window', includeUncontrolled: true })
      .then((clientList) => {
        for (const client of clientList) {
          if (client.url.includes(self.location.origin) && 'focus' in client) {
            client.navigate(url);
            return client.focus();
          }
        }
        return clients.openWindow(url);
      })
  );
});

console.log('[ServiceWorker] Service Worker carregado');
