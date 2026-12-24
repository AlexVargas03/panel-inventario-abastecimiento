/* Reemplazo del entorno del Claude Dashboard (window.dash) para usar pagina.html dentro de Streamlit.
 * Python escribe los datos en un archivo JSON de esta carpeta y manda su dirección como argumento;
 * aquí se cargan y se exponen con la misma API que usa la página: dash.calc, dash.loader, dash.data,
 * dash.onData, dash.params, dash.setParams, dash.resetParams, dash.setLink, dash.refresh y dash.colors. */
(function () {
  'use strict';
  // Valores por defecto de los filtros, como en el panel de Claude (resetParams vuelve a ellos)
  var DEF = { so_n: 10 };
  var calcs = {}, loaders = {}, callbacks = [], cache = {}, raw = null, params = Object.assign({}, DEF), version = null, cargando = null;

  /* Histórico del conteo (hist.js): cada año y la tabla de artículos. La app los deja listos en historico/ una vez al día
   * y manda en args.historico las rutas de los que ya están: esos se leen directo cuando la página los necesita (o antes,
   * al abrir el calendario). Si uno aún no está, se le pide a la app con un aviso y ella devuelve la ruta. */
  var LAZY = { cc_art: 1 }, extra = {}, estadoH = {}, rutasH = {}, esperaH = {}, timerH = null;
  for (var y = 2018; y <= 2026; y++) LAZY['hy' + y] = 1;
  function cargarH(k) {
    if (estadoH[k] === 'cargando' || extra[k] !== undefined) return;
    estadoH[k] = 'cargando';
    fetch(rutasH[k]).then(function (r) { if (!r.ok) throw new Error('HTTP ' + r.status); return r.json(); })
      .then(function (d) { extra[k] = d; estadoH[k] = 'ok'; if (esperaH[k]) { cache = {}; fire(); } })
      .catch(function (e) {
        console.error('Histórico ' + k, e);
        if (esperaH[k]) { estadoH[k] = 'error'; cache = {}; fire(); }
        else { delete estadoH[k]; delete rutasH[k]; }   // era una precarga: si luego se necesita, se pide a la app
      });
  }
  // Al abrir el calendario se adelanta lo que hará falta al retroceder: los artículos y el año anterior al del panel
  function precargarH() {     // cargarH no repite lo que ya está o se está bajando
    var pm = String(window.ccPM || ''), y = +pm.slice(0, 4) || new Date().getFullYear();
    ['cc_art', 'hy' + (y - 1)].concat(+pm.slice(5, 7) > 1 ? ['hy' + y] : []).forEach(function (k) { if (rutasH[k]) cargarH(k); });
  }
  document.addEventListener('pointerdown', function (e) { if (e.target && e.target.closest && e.target.closest('#cc-fc')) precargarH(); }, true);
  function pedirHistorico(id) {
    if (estadoH[id]) return;
    estadoH[id] = 'pedido';
    if (timerH) return;
    timerH = setTimeout(function () {   // junta lo que se pidió en el mismo momento (artículos + año) en un solo aviso
      timerH = null;
      var nombres = Object.keys(estadoH).filter(function (k) { return estadoH[k] === 'pedido'; });
      if (nombres.length) send('streamlit:setComponentValue', { value: { id: 'hist-' + Date.now() + '-' + nombres.join('.'), tipo: 'historico', nombres: nombres }, dataType: 'json' });
    }, 0);
  }
  function recibirHistorico(h) {
    Object.keys(h || {}).forEach(function (k) {
      if (!LAZY[k] || extra[k] !== undefined || estadoH[k] === 'error' || estadoH[k] === 'cargando') return;
      if (!h[k]) { if (estadoH[k] === 'pedido') { estadoH[k] = 'error'; cache = {}; fire(); } return; }
      rutasH[k] = h[k];                       // solo se guarda la ruta; se baja cuando la página la necesite
      if (estadoH[k] === 'pedido') { delete estadoH[k]; cargarH(k); }
    });
  }

  function compute(id) {
    if (cache[id]) return cache[id];
    if (!raw) return { status: 'loading', data: null, rows: [], columns: [], message: '' };
    var r;
    try {
      if (LAZY[id]) {
        if (extra[id] !== undefined) r = { status: 'ok', data: extra[id] };
        else if (estadoH[id] === 'error') r = { status: 'error', data: null, error: 'No se pudo traer ' + id };
        else {
          esperaH[id] = 1;
          if (rutasH[id]) cargarH(id); else pedirHistorico(id);
          r = { status: 'loading', data: null };
        }
      } else if (Object.prototype.hasOwnProperty.call(raw, id)) {
        r = { status: 'ok', data: raw[id] };
      } else if (calcs[id]) {
        var ins = (calcs[id].inputs || []).map(compute);
        var bad = ins.find(function (x) { return x.status !== 'ok'; });
        r = bad ? { status: bad.status, data: null, error: bad.error }
                : { status: 'ok', data: calcs[id].fn.apply(null, ins.map(function (x) { return x.data; })) };
      } else {
        r = { status: 'error', data: null, error: 'No hay datos para "' + id + '"' };
      }
    } catch (e) {
      console.error('Error en ' + id, e);
      r = { status: 'error', data: null, error: String(e && e.message || e) };
    }
    // Mismos campos que el entorno de Claude: rows, columns y message además de data y error
    r.rows = r.data || [];
    r.columns = Array.isArray(r.data) && r.data[0] && typeof r.data[0] === 'object' ? Object.keys(r.data[0]) : [];
    r.message = r.error || '';
    cache[id] = r;
    return r;
  }

  function fire() {
    callbacks.forEach(function (fn) { try { fn(); } catch (e) { console.error(e); } });
    reportHeight();
  }

  window.dash = {
    colors: ['#2a78d6', '#eb6834', '#1baf7a', '#eda100', '#e87ba4', '#008300', '#6250d6', '#e34948'],
    calc: function (id, def) { calcs[id] = def; },
    loader: function (id, def) { loaders[id] = def; },
    data: compute,
    onData: function (fn) { callbacks.push(fn); if (raw) { try { fn(); } catch (e) { console.error(e); } } },
    params: function () { return Object.assign({}, params); },
    // Como el runtime del panel: al cambiar un filtro se recalcula (hay cálculos que leen dash.params(), p. ej. cc_base
    // con los años del histórico); la página memoriza cada cálculo, así que los que no cambian no cuestan nada.
    setParams: function (o) {
      Object.keys(o || {}).forEach(function (k) { if (o[k] === null || o[k] === undefined) delete params[k]; else params[k] = o[k]; });
      cache = {}; fire();
    },
    resetParams: function () { params = Object.assign({}, DEF); cache = {}; fire(); },
    setLink: function () {},
    refresh: function () { cache = {}; fire(); },
    _setData: function (d, v) { version = v; raw = d; cache = {}; fire(); }
  };

  function aFilas(tables) {
    var out = {};
    Object.keys(tables || {}).forEach(function (k) {
      var t = tables[k];
      out[k] = t.rows.map(function (r) { var o = {}; t.cols.forEach(function (c, i) { o[c] = r[i]; }); return o; });
    });
    return out;
  }

  /* Descargas (botón "Descargar CSV" de la página) */
  window.claude = {
    use: function (name) {
      if (name !== 'downloads') return Promise.reject({ code: 'unavailable' });
      return Promise.resolve({ save: function (o) { window.descargar(o.filename || 'datos.csv', o.data); return Promise.resolve(); } });
    }
  };
  window.descargar = function (nombre, texto, tipo) {
    var blob = new Blob([texto], { type: tipo || 'text/csv;charset=utf-8' });
    var a = document.createElement('a');
    a.href = URL.createObjectURL(blob); a.download = nombre;
    document.body.appendChild(a); a.click();
    setTimeout(function () { URL.revokeObjectURL(a.href); a.remove(); }, 1000);
  };

  /* Protocolo de componentes de Streamlit (sin librerías) */
  function send(type, extra) {
    window.parent.postMessage(Object.assign({ isStreamlitMessage: true, type: type }, extra || {}), '*');
  }
  window.stSend = send;
  var lastH = 0;
  function alto() {
    if (document.body.classList.contains('ia-on')) {
      var h = 860;
      try {
        var top = window.frameElement ? Math.max(0, window.frameElement.getBoundingClientRect().top) : 0;
        if (!window.__iaTop) window.__iaTop = Math.min(top, 120) || 40;
        h = window.parent.innerHeight - window.__iaTop - 6;
      } catch (e) { /* sin acceso al padre */ }
      return Math.max(560, h);
    }
    return Math.ceil(document.body.getBoundingClientRect().height) + 4;
  }
  function reportHeight() {
    var h = alto();
    if (Math.abs(h - lastH) > 1) { lastH = h; send('streamlit:setFrameHeight', { height: h }); }
  }
  window.reportHeight = reportHeight;
  try { window.parent.addEventListener('resize', reportHeight); } catch (e) { /* nada */ }

  window.addEventListener('message', function (ev) {
    var m = ev.data;
    if (!m || m.type !== 'streamlit:render' || !m.args) return;
    var a = m.args;
    // Último día con ventas cargadas: el mes en curso se mide hasta ahí (vcNow de la página)
    if (a.corte_ventas && a.corte_ventas !== window.CORTE_VENTAS) {
      window.CORTE_VENTAS = a.corte_ventas;
      if (raw) window.dash.refresh();
    }
    if (a.version && a.version !== version && a.version !== cargando) {
      cargando = a.version;
      if (a.data_url) {
        fetch(a.data_url).then(function (r) { if (!r.ok) throw new Error('HTTP ' + r.status); return r.json(); })
          .then(function (t) { window.dash._setData(aFilas(t), a.version); })
          .catch(function (e) {
            cargando = null;
            var box = document.getElementById('dash-error');
            if (box) { box.hidden = false; box.textContent = 'No pude cargar los datos del panel: ' + e.message; }
          });
      } else if (a.tables) {
        window.dash._setData(aFilas(a.tables), a.version);
      }
    }
    if (a.historico) recibirHistorico(a.historico);
    if (window.iaRender) { try { window.iaRender(a); } catch (e) { console.error(e); } }
    reportHeight();
  });
  window.addEventListener('load', function () {
    send('streamlit:componentReady', { apiVersion: 1 });
    reportHeight();
    if (window.ResizeObserver) new ResizeObserver(reportHeight).observe(document.body);
  });
  window.addEventListener('error', function (e) {
    var box = document.getElementById('dash-error');
    if (box) { box.hidden = false; box.textContent = 'Error en la página: ' + (e.message || e); }
  });
})();
