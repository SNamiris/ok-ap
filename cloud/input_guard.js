(() => {
  function rectangle(el) {
    const video = el.tagName === 'VIDEO';
    const w = video ? el.videoWidth : el.width, h = video ? el.videoHeight : el.height;
    let {x,y,width,height} = el.getBoundingClientRect();
    if (getComputedStyle(el).objectFit === 'contain') {
      const aspect = w && h ? w/h : 16/9;
      const fitted = Math.min(width, height*aspect);
      x += (width-fitted)/2; y += (height-fitted/aspect)/2; width=fitted; height=fitted/aspect;
    }
    if (width < 16 || height < 9 || Math.abs(width/height - 16/9) > .025 ||
        x < -.5 || y < -.5 || x+width > innerWidth+.5 || y+height > innerHeight+.5) return null;
    return {x,y,width,height};
  }
  function surface() {
    if (window !== top || location.origin !== 'https://azurpromilia.manjuu.com' ||
        !/^\/cloudgame\/play\/?$/.test(location.pathname)) return null;
    const host = document.getElementById('gameVideo');
    const el = host?.querySelector('video#WelinkGameVideo,canvas#WelinkGameVideo');
    if (!el) return null;
    const video = el.tagName === 'VIDEO';
    if (video && (el.readyState < 2 || el.paused)) return null;
    const w = video ? el.videoWidth : el.width, h = video ? el.videoHeight : el.height;
    const rect = rectangle(el);
    if (!w || !h || Math.abs(w/h - 16/9) > .025 || !rect ||
        !host.contains(document.elementFromPoint(rect.x+rect.width/2, rect.y+rect.height/2))) return null;
    return {el,host,...rect};
  }
  const newStamp = () => {
    const [seconds, millis] = crypto.getRandomValues(new Uint32Array(2));
    return 4102444800 + seconds + millis % 1000 / 1000;
  };
  // The surface stamp owns a hold. Each dispatch has a distinct CDP timestamp
  // so a new attempt cannot consume an earlier receipt on that surface.
  let stamp = newStamp(), sequence = stamp, lastSurface;
  let gameFocusLost = true, surfaceReadyAt = 0;
  const grants = new Map(), pressed = new Map();
  function currentSurface() {
    const s = surface();
    if (s) {
      if (!lastSurface || s.el !== lastSurface.el || s.host !== lastSurface.host) {
        if (lastSurface) { stamp = newStamp(); grants.clear(); pressed.clear(); }
        gameFocusLost = true;
        // The stream can be visible before Welink has attached its focus listener.
        surfaceReadyAt = performance.now() + 1500;
      }
      lastSurface = s;
    }
    return s;
  }
  // Welink can stop accepting keydown even when activeElement is still the video.
  function loseGameFocus(e) {
    if ((e.type === 'blur' && e.target === window) ||
        e.target === lastSurface?.el || e.target === lastSurface?.host) gameFocusLost = true;
  }
  window.addEventListener('blur', loseGameFocus, true);
  window.addEventListener('mouseleave', loseGameFocus, true);
  Object.defineProperty(window, '__okApSurface', {value:() => {
    const s = currentSurface();
    return s ? {...s, stamp} : null;
  }});
  Object.defineProperty(window, '__okApResume', {value:() => {
    if (window !== top || location.origin !== 'https://azurpromilia.manjuu.com' ||
        location.pathname.replace(/\/$/, '') !== '/cloudgame') return false;
    const button = [...document.querySelectorAll('button')].find(b =>
      b.innerText.trim() === '继续游戏' && !b.disabled && b.offsetWidth);
    if (button) button.click();
    return !!button;
  }});
  Object.defineProperty(window, '__okApText', {value:text => {
    const s = currentSurface();
    return !!s && s.host.contains(document.activeElement) && document.execCommand('insertText', false, text);
  }});
  const editable = el => el?.closest('input,textarea,[contenteditable],iframe');
  const keyTarget = (host, el) => el && !editable(el) && !el.closest('button,a[href]') &&
    (el === document.body || el === document.documentElement || host.contains(el));
  function keyboardFocus(s, id) {
    const active = document.activeElement;
    if (!keyTarget(s.host, active)) return null;
    const settled = performance.now() >= surfaceReadyAt;
    if (active === s.el && !gameFocusLost && settled) return active;
    if (pressed.size) {
      // Welink resets held keys on blur. Keep the current target during a hold.
      if (active !== s.el) return id === 'key:KeyM' && !s.host.contains(active) ? null : active;
      s.el.dispatchEvent(new FocusEvent('focus'));
    } else {
      if (!keyTarget(s.host, s.el)) return null;
      if (!s.el.hasAttribute('tabindex')) s.el.setAttribute('tabindex', '-1');
      if (active === s.el) {
        s.el.blur();
        // A blur handler may have opened an editor or replaced the stream.
        if (!keyTarget(s.host, document.activeElement) || currentSurface()?.el !== s.el) return null;
      }
      s.el.focus({preventScroll:true});
    }
    const current = currentSurface();
    if (current?.host !== s.host || current.el !== s.el || document.activeElement !== s.el) return null;
    if (settled) gameFocusLost = false;
    return s.el;
  }
  let mapDown = 0, mapUp = 0;
  Object.defineProperty(window, '__okApMapInput', {value:() => {
    const s = currentSurface();
    if (!s) return null;
    const where = el => !el ? 'none' : s.host.contains(el) ? (keyTarget(s.host,el) ? 'game' : 'control') :
      (el === document.body || el === document.documentElement) ? 'page' : 'outside';
    return {focus:where(document.activeElement), lock:where(document.pointerLockElement), down:mapDown, up:mapUp};
  }});
  const sameSurface = g => location.pathname === g.path && document.getElementById('gameVideo') === g.host &&
    g.host.querySelector('video#WelinkGameVideo,canvas#WelinkGameVideo') === g.el;
  const safeFocus = g => !editable(document.activeElement) && (document.activeElement === g.focus ||
    keyTarget(g.host, document.activeElement) || document.activeElement === g.target);
  const dragTarget = (g, hit) => !!hit && g.host.contains(hit) && g.target.contains(hit) && !editable(hit);
  const project = (r, px, py) => [r.x+r.width*px/1920, r.y+r.height*py/1080];
  const atPoint = (r, g, e) => {
    if (!r) return false;
    const [x,y] = project(r,g.px,g.py);
    return Math.abs(e.clientX-x) <= 1 && Math.abs(e.clientY-y) <= 1;
  };
  const slot = (action, id) => action === 'up' ? 'up:'+id : id.startsWith('key:') ? id : 'mouse';
  const modifiers = (add, remove) => {
    let mask = 0;
    for (const id of [...pressed.keys(), add]) {
      if (!id || id === remove) continue;
      if (/^key:Control(Left|Right)$/.test(id)) mask |= 2;
      if (/^key:Alt(Left|Right)$/.test(id)) mask |= 1;
      if (/^key:Shift(Left|Right)$/.test(id)) mask |= 8;
    }
    return mask;
  };
  const buttons = (add, remove) => {
    let mask = 0;
    for (const [id,bit] of [['mouse:left',1],['mouse:right',2],['mouse:middle',4]])
      if (id !== remove && (id === add || pressed.has(id))) mask |= bit;
    return mask;
  };
  function arm(action, id, grant, x, y) {
    const token = ++sequence;
    const g = {...grant, token, action, id, result:null, notify:null};
    grants.set(slot(action,id), g);
    const add = action === 'down' ? id : null, remove = action === 'up' ? id : null;
    return {x,y,stamp,token,held:pressed.get(id)?.token,modifiers:modifiers(add,remove),buttons:buttons(add,remove)};
  }
  Object.defineProperty(window, '__okApArm', {value:(action, id, px, py, until) => {
    const s = currentSurface();
    if (!s) return null;
    const key = id.startsWith('key:');
    const focus = key && action === 'down' ? keyboardFocus(s, id) : document.activeElement;
    const [x,y] = project(s,px,py);
    const target = key ? focus : document.elementFromPoint(x,y);
    if (!target || editable(target) || !(key ? keyTarget(s.host,target) : s.host.contains(target))) return null;
    if (action === 'move' && [...pressed.values()].some(g =>
        g.id.startsWith('mouse:') && (!sameSurface(g) || !safeFocus(g) || !dragTarget(g,target)))) return null;
    return arm(action,id,{el:s.el,host:s.host,focus,target,path:location.pathname,px,py,until},x,y);
  }});
  Object.defineProperty(window, '__okApReleaseState', {value:(id, surfaceStamp, owner, px, py) => {
    currentSurface();
    if (surfaceStamp !== stamp) return 'replaced';
    const pending = grants.get(slot('down',id));
    const g = pressed.get(id);
    if (pending?.id === id && pending.action === 'down' && (pending.token === owner || g?.token === owner))
      grants.delete(slot('down',id));
    if (!g || g.token !== owner) return 'unpressed';
    if (!sameSurface(g) || !g.target.isConnected || (id.startsWith('mouse:') && !g.host.contains(g.target))) {
      pressed.delete(id);
      return 'replaced';
    }
    if (editable(g.target) || !safeFocus(g)) return null;
    if (id.startsWith('key:')) return arm('up',id,{...g,owner},0,0);
    const r = rectangle(g.el);
    if (!r) return null;
    // The last confirmed point may have been covered since the move. The
    // original down point is also safe if it still hits the original target.
    for (const [lx,ly] of [[px,py],[g.px,g.py]]) {
      const [x,y] = project(r,lx,ly);
      if (dragTarget(g,document.elementFromPoint(x,y))) return arm('up',id,{...g,owner,px:lx,py:ly},x,y);
    }
    return null;
  }});
  Object.defineProperty(window, '__okApReceived', {value:async (action,id,token) => {
    const g = grants.get(slot(action,id));
    if (!g || g.token !== token || g.action !== action) return null;
    if (g.result === null) {
      await new Promise(resolve => {
        const timer = setTimeout(resolve, 450);
        g.notify = () => { clearTimeout(timer); resolve(); };
      });
    }
    if (g.result === null && grants.get(slot(action,id)) === g) grants.delete(slot(action,id));
    return g.result;
  }});
  const primary = {down:['keydown','mousedown'],up:['keyup','mouseup'],move:['mousemove'],wheel:['wheel']};
  function guard(e) {
    if (!e.isTrusted || e.timeStamp < performance.now()+3600000) return;
    const eventTime = performance.timeOrigin+e.timeStamp;
    const s = currentSurface();
    const g = [...grants.values()].find(v => Math.abs(eventTime-v.token*1000)<25);
    const key = e instanceof KeyboardEvent;
    let allowed = false;
    if (g) {
      if (g.action === 'up') {
        allowed = sameSurface(g) && safeFocus(g) && (key ?
          g.id === 'key:'+e.code && keyTarget(g.host,e.target) && e.target === document.activeElement :
          atPoint(rectangle(g.el),g,e) && dragTarget(g,document.elementFromPoint(e.clientX,e.clientY)) &&
          e.composedPath().includes(g.target));
        if (primary.up.includes(e.type) || e.type === 'pointerup') allowed &&= pressed.get(g.id)?.token === g.owner;
      } else {
        allowed = s?.el === g.el && e.composedPath().includes(g.target) && (key ?
          g.id === 'key:'+e.code && g.focus === document.activeElement && keyTarget(s.host,e.target) :
          atPoint(s,g,e) && g.target === document.elementFromPoint(e.clientX,e.clientY));
        if (allowed && g.action === 'move') allowed = [...pressed.values()].every(p =>
          !p.id.startsWith('mouse:') || (safeFocus(p) && dragTarget(p,e.target)));
      }
      const mask = (e.altKey ? 1 : 0) | (e.ctrlKey ? 2 : 0) | (e.shiftKey ? 8 : 0);
      const add = g.action === 'down' ? g.id : null, remove = g.action === 'up' ? g.id : null;
      if (g.action === 'down' && g.until != null && Date.now() >= g.until) allowed = false;
      allowed &&= mask === modifiers(add,remove);
      if (!key && (g.action === 'down' || g.action === 'up') && /(?:down|up)$/.test(e.type))
        allowed &&= g.id === 'mouse:' + ['left','middle','right'][e.button];
      if (!key && primary[g.action].includes(e.type)) allowed &&= e.buttons === buttons(add,remove);
      if (allowed && g.action === 'down' && e.type === 'pointerdown' && !pressed.has(g.id)) pressed.set(g.id,g);
      if (primary[g.action].includes(e.type)) {
        if (allowed && g.action === 'down' && !pressed.has(g.id)) pressed.set(g.id,g);
        if (allowed && g.action === 'up') pressed.delete(g.id);
        g.result = !!allowed;
        g.notify?.();
      }
    }
    if (allowed) {
      if (key && e.code === 'KeyM' && s && e.composedPath().includes(s.host)) {
        const count = event => {
          if (event !== e) return;
          if (e.type === 'keydown') mapDown++;
          if (e.type === 'keyup') mapUp++;
        };
        s.host.addEventListener(e.type,count,true);
        setTimeout(() => s.host.removeEventListener(e.type,count,true),0);
      }
      Object.defineProperty(e,'timeStamp',{value:performance.now()});
      return;
    }
    e.preventDefault();
    e.stopImmediatePropagation();
  }
  for (const type of ['keydown','keypress','keyup','pointerdown','pointerup','pointermove',
       'pointerover','pointerout','pointerenter','pointerleave','mousedown','mouseup','mousemove',
       'mouseover','mouseout','mouseenter','mouseleave','wheel','click','auxclick','dblclick','contextmenu'])
    window.addEventListener(type, guard, {capture:true, passive:false});
})()
