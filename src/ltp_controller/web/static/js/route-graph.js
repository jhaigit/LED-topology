// LTP Route Graph - visual node-graph view for routes
window.LtpRouteGraph = (function() {
    let canvas, ctx;
    let sources = [], sinks = [], routes = [];
    let nodePositions = {};  // Stored positions keyed by device id
    let selectedCable = null;
    let hoveredCable = null;
    let selectedNode = null;
    let selectedNodes = new Set();
    let dragTarget = null;
    let dragOffset = { x: 0, y: 0 };
    let dragStartPos = { x: 0, y: 0 };
    let dragMoved = false;
    let pendingCable = null;  // For drag-to-connect
    const DRAG_THRESHOLD = 5;  // Pixels of movement before a click becomes a drag
    let storageKey = 'ltp-route-graph-positions';

    // Node width shrinks to fit narrow screens (phones): two columns of
    // nodes plus room between them for the cables.
    const NODE_W_MAX = 160;
    const NODE_W_MIN = 96;
    const NODE_H = 36;
    const PORT_R = 6;
    const PAD = 20;
    const CABLE_GAP = 48;          // min horizontal room between the columns
    // A fingertip is far less precise than a mouse pointer.
    const PORT_HIT_MOUSE = PORT_R + 4;
    const PORT_HIT_TOUCH = 20;
    const CABLE_HIT_MOUSE = 8;
    const CABLE_HIT_TOUCH = 14;
    const LONG_PRESS_MS = 500;     // touch long-press = right-click
    const DOUBLE_TAP_MS = 350;     // touch double-tap = double-click
    let nodeW = NODE_W_MAX;
    let cssW = 600, cssH = 400;    // canvas size in CSS pixels (drawing units)
    let layoutWidth = null;        // canvas width the stored x positions are for
    let pointerType = 'mouse';     // of the gesture in progress
    let longPressTimer = null;
    let longPressFired = false;
    let pressClient = null;        // {x, y, cx, cy} where the touch went down
    let emptyTap = false;          // touch went down on empty space
    let lastCableTap = { id: null, t: 0 };

    function computeNodeW(w) {
        return Math.max(NODE_W_MIN, Math.min(NODE_W_MAX, Math.floor((w - 2 * PAD - CABLE_GAP) / 2)));
    }
    function isTouch() { return pointerType !== 'mouse'; }
    function portHit() { return isTouch() ? PORT_HIT_TOUCH : PORT_HIT_MOUSE; }

    // opts.storageKey: localStorage key for positions (default: 'ltp-route-graph-positions')
    function init(canvasEl, srcData, sinkData, routeData, opts) {
        canvas = canvasEl;
        ctx = canvas.getContext('2d');
        sources = srcData;
        sinks = sinkData;
        routes = routeData;
        if (opts && opts.storageKey) storageKey = opts.storageKey;

        // Load saved positions. Format 2 records the canvas width they were
        // laid out at, so a narrower screen can rescale them; the older plain
        // map is read as-is and only clamped onto the canvas.
        const saved = localStorage.getItem(storageKey);
        if (saved) {
            try {
                const parsed = JSON.parse(saved);
                if (parsed && parsed.v === 2) {
                    nodePositions = parsed.positions || {};
                    layoutWidth = parsed.width || null;
                } else {
                    nodePositions = parsed || {};
                }
            } catch (e) { nodePositions = {}; }
        }

        // Size the canvas (rescaling saved positions), then place new nodes.
        resizeCanvas();
        autoLayout();

        // Pointer events cover mouse, touch and pen alike.
        canvas.addEventListener('pointerdown', onPointerDown);
        canvas.addEventListener('pointermove', onPointerMove);
        canvas.addEventListener('pointerup', onPointerUp);
        canvas.addEventListener('pointercancel', onPointerCancel);
        // Claim a touch only when it lands on something interactive, so a
        // swipe over empty graph space still scrolls the page.
        canvas.addEventListener('touchstart', onTouchStart, { passive: false });
        canvas.addEventListener('dblclick', onDblClick);
        canvas.addEventListener('contextmenu', onContextMenu);
        canvas.style.userSelect = 'none';
        canvas.style.webkitUserSelect = 'none';
        canvas.style.webkitTouchCallout = 'none';
        canvas.style.display = 'block';

        window.addEventListener('resize', resizeCanvas);
        draw();

        // Re-measure after the browser completes layout — container.clientWidth
        // may not reflect the final width when init() runs synchronously from
        // an inline script before the first paint.
        requestAnimationFrame(() => resizeCanvas());
    }

    function resizeCanvas() {
        const container = canvas.parentElement;
        const w = container.clientWidth;
        if (!w) return;  // not laid out yet
        const newNodeW = computeNodeW(w);
        // Rescale x so a node at either edge stays at that edge.
        if (layoutWidth && layoutWidth !== w) {
            const oldSpan = layoutWidth - computeNodeW(layoutWidth);
            const newSpan = w - newNodeW;
            if (oldSpan > 0) {
                for (const id in nodePositions) {
                    nodePositions[id].x = nodePositions[id].x * newSpan / oldSpan;
                }
            }
        }
        layoutWidth = w;
        cssW = w;
        nodeW = newNodeW;
        let maxY = 0;
        for (const id in nodePositions) maxY = Math.max(maxY, nodePositions[id].y);
        cssH = Math.max(
            300,
            (Math.max(sources.length, sinks.length) + 1) * 50 + 40,
            maxY + NODE_H + PAD
        );
        for (const id in nodePositions) clampOnCanvas(nodePositions[id]);
        // Back the canvas with device pixels so it is sharp on phones.
        const dpr = window.devicePixelRatio || 1;
        canvas.style.width = cssW + 'px';
        canvas.style.height = cssH + 'px';
        canvas.width = Math.round(cssW * dpr);
        canvas.height = Math.round(cssH * dpr);
        ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
        draw();
    }

    function clampOnCanvas(pos) {
        pos.x = Math.max(0, Math.min(cssW - nodeW, pos.x));
        pos.y = Math.max(0, Math.min(cssH - NODE_H, pos.y));
    }

    function autoLayout() {
        const pad = PAD;
        const spacing = 50;

        function nextFreeY(usedY) {
            let y = pad;
            while (usedY.has(y)) y += spacing;
            usedY.add(y);
            return y;
        }

        const usedSrcY = new Set(
            sources.filter(s => nodePositions[s.id]).map(s => nodePositions[s.id].y)
        );
        sources.forEach(s => {
            if (!nodePositions[s.id]) {
                nodePositions[s.id] = { x: pad, y: nextFreeY(usedSrcY) };
            }
        });

        const usedSinkY = new Set(
            sinks.filter(s => nodePositions[s.id]).map(s => nodePositions[s.id].y)
        );
        sinks.forEach(s => {
            if (!nodePositions[s.id]) {
                nodePositions[s.id] = {
                    x: cssW - nodeW - pad,
                    y: nextFreeY(usedSinkY)
                };
            }
        });
    }

    function savePositions() {
        localStorage.setItem(storageKey, JSON.stringify(
            { v: 2, width: layoutWidth, positions: nodePositions }
        ));
    }

    function draw() {
        if (!ctx) return;
        const w = cssW;
        const h = cssH;

        // Clear
        const bgColor = getComputedStyle(document.documentElement).getPropertyValue('--bg-primary').trim() || '#1a1a2e';
        ctx.fillStyle = bgColor;
        ctx.fillRect(0, 0, w, h);

        // Draw cables first (under nodes)
        routes.forEach(route => {
            drawCable(route);
        });

        // Draw pending cable
        if (pendingCable) {
            ctx.beginPath();
            ctx.setLineDash([5, 5]);
            ctx.strokeStyle = '#aaa';
            ctx.lineWidth = 2;
            ctx.moveTo(pendingCable.x1, pendingCable.y1);
            ctx.lineTo(pendingCable.x2, pendingCable.y2);
            ctx.stroke();
            ctx.setLineDash([]);
        }

        // Draw source nodes
        sources.forEach(s => {
            const pos = nodePositions[s.id];
            if (!pos) return;
            const isSel = selectedNode === s.id || selectedNodes.has(s.id);
            drawNode(pos.x, pos.y, s.name, s.online, 'source', s.type === 'virtual', isSel);
            // Output port (right side)
            drawPort(pos.x + nodeW, pos.y + NODE_H / 2, s.online);
        });

        // Draw sink nodes
        sinks.forEach(s => {
            const pos = nodePositions[s.id];
            if (!pos) return;
            const isGroup = s.type === 'group';
            const isSel = selectedNode === s.id || selectedNodes.has(s.id);
            drawNode(pos.x, pos.y, s.name, s.online, 'sink', false, isSel, isGroup ? undefined : s.backend_connected, isGroup);
            // Input port (left side)
            drawPort(pos.x, pos.y + NODE_H / 2, s.online);
        });
    }

    function drawNode(x, y, name, online, type, isVirtual, isSelected, backendConnected, isGroup) {
        const serialDown = type === 'sink' && backendConnected === false;
        const errorColor = getComputedStyle(document.documentElement).getPropertyValue('--error').trim() || '#e94560';
        const groupColor = '#4dc9f6';
        const borderColor = isSelected ?
            (getComputedStyle(document.documentElement).getPropertyValue('--accent').trim() || '#e94560') :
            isGroup ? groupColor :
            online ?
            (getComputedStyle(document.documentElement).getPropertyValue('--success').trim() || '#4caf50') :
            (getComputedStyle(document.documentElement).getPropertyValue('--text-secondary').trim() || '#a0a0a0');
        const cardColor = getComputedStyle(document.documentElement).getPropertyValue('--bg-card').trim() || '#0f3460';
        const textColor = getComputedStyle(document.documentElement).getPropertyValue('--text-primary').trim() || '#eaeaea';

        // Tint the fill when serial backend is down
        ctx.fillStyle = serialDown ? '#3a1020' : cardColor;
        ctx.strokeStyle = serialDown && !isSelected ? errorColor : borderColor;
        ctx.lineWidth = isSelected ? 2.5 : (isGroup ? 2 : 1.5);
        if (serialDown && !isSelected) ctx.setLineDash([4, 3]);

        // Rounded rect
        const r = 4;
        ctx.beginPath();
        ctx.moveTo(x + r, y);
        ctx.lineTo(x + nodeW - r, y);
        ctx.quadraticCurveTo(x + nodeW, y, x + nodeW, y + r);
        ctx.lineTo(x + nodeW, y + NODE_H - r);
        ctx.quadraticCurveTo(x + nodeW, y + NODE_H, x + nodeW - r, y + NODE_H);
        ctx.lineTo(x + r, y + NODE_H);
        ctx.quadraticCurveTo(x, y + NODE_H, x, y + NODE_H - r);
        ctx.lineTo(x, y + r);
        ctx.quadraticCurveTo(x, y, x + r, y);
        ctx.closePath();
        ctx.fill();
        ctx.stroke();
        ctx.setLineDash([]);

        // Status dot / group icon
        if (isGroup) {
            ctx.fillStyle = groupColor;
            const cx = x + 14, cy = y + NODE_H / 2;
            ctx.fillRect(cx - 5, cy - 5, 7, 4);
            ctx.fillRect(cx - 3, cy - 1, 7, 4);
            ctx.fillRect(cx - 1, cy + 3, 7, 4);
        } else {
            ctx.fillStyle = borderColor;
            ctx.beginPath();
            ctx.arc(x + 14, y + NODE_H / 2, 4, 0, Math.PI * 2);
            ctx.fill();
        }

        // Name
        ctx.fillStyle = serialDown ? errorColor : textColor;
        ctx.font = '12px -apple-system, sans-serif';
        ctx.textBaseline = 'middle';
        let label = name;
        if (isVirtual) label = 'VS: ' + label;
        const maxLabel = nodeW - 32;
        if (ctx.measureText(label).width > maxLabel) {
            while (label.length > 1 && ctx.measureText(label + '\u2026').width > maxLabel) {
                label = label.slice(0, -1);
            }
            label += '\u2026';
        }
        ctx.fillText(label, x + 24, y + NODE_H / 2);
    }

    function drawPort(x, y, online) {
        const color = online ?
            (getComputedStyle(document.documentElement).getPropertyValue('--success').trim() || '#4caf50') :
            '#666';
        ctx.fillStyle = color;
        ctx.beginPath();
        ctx.arc(x, y, PORT_R, 0, Math.PI * 2);
        ctx.fill();
        ctx.strokeStyle = '#333';
        ctx.lineWidth = 1;
        ctx.stroke();
    }

    function drawCable(route) {
        const srcPos = nodePositions[route.source_id];
        const sinkPos = nodePositions[route.sink_id];
        if (!srcPos || !sinkPos) return;

        const x1 = srcPos.x + nodeW;
        const y1 = srcPos.y + NODE_H / 2;
        const x2 = sinkPos.x;
        const y2 = sinkPos.y + NODE_H / 2;

        const isSelected = selectedCable === route.id;
        const isHovered = hoveredCable === route.id;

        let color;
        if (!route.enabled) {
            color = '#666';
        } else if (route.status === 'connected') {
            color = getComputedStyle(document.documentElement).getPropertyValue('--success').trim() || '#4caf50';
        } else if (route.status === 'error') {
            color = getComputedStyle(document.documentElement).getPropertyValue('--error').trim() || '#f44336';
        } else {
            color = getComputedStyle(document.documentElement).getPropertyValue('--warning').trim() || '#ff9800';
        }

        ctx.beginPath();
        ctx.strokeStyle = color;
        ctx.lineWidth = isSelected ? 3 : (isHovered ? 2.5 : 2);
        if (!route.enabled) ctx.setLineDash([5, 5]);

        // Bezier curve
        const cpx = Math.abs(x2 - x1) * 0.4;
        ctx.moveTo(x1, y1);
        ctx.bezierCurveTo(x1 + cpx, y1, x2 - cpx, y2, x2, y2);
        ctx.stroke();
        ctx.setLineDash([]);

        // Route name label at midpoint
        const mx = (x1 + x2) / 2;
        const my = (y1 + y2) / 2;
        ctx.fillStyle = getComputedStyle(document.documentElement).getPropertyValue('--text-secondary').trim() || '#a0a0a0';
        ctx.font = '10px -apple-system, sans-serif';
        ctx.textAlign = 'center';
        ctx.textBaseline = 'bottom';
        ctx.fillText(route.name, mx, my - 4);
        ctx.textAlign = 'left';
    }

    // Hit testing
    function getNodeAt(mx, my) {
        const all = [...sources, ...sinks];
        for (const item of all) {
            const pos = nodePositions[item.id];
            if (!pos) continue;
            if (mx >= pos.x && mx <= pos.x + nodeW && my >= pos.y && my <= pos.y + NODE_H) {
                return item;
            }
        }
        return null;
    }

    function getCableAt(mx, my) {
        for (const route of routes) {
            const srcPos = nodePositions[route.source_id];
            const sinkPos = nodePositions[route.sink_id];
            if (!srcPos || !sinkPos) continue;

            const x1 = srcPos.x + nodeW;
            const y1 = srcPos.y + NODE_H / 2;
            const x2 = sinkPos.x;
            const y2 = sinkPos.y + NODE_H / 2;

            // Check distance to bezier (approximate with line segments)
            for (let t = 0; t <= 1; t += 0.05) {
                const cpx = Math.abs(x2 - x1) * 0.4;
                const px = bezierPoint(x1, x1 + cpx, x2 - cpx, x2, t);
                const py = bezierPoint(y1, y1, y2, y2, t);
                const dist = Math.sqrt((mx - px) ** 2 + (my - py) ** 2);
                if (dist < (isTouch() ? CABLE_HIT_TOUCH : CABLE_HIT_MOUSE)) return route;
            }
        }
        return null;
    }

    function bezierPoint(p0, p1, p2, p3, t) {
        const t2 = t * t;
        const t3 = t2 * t;
        const mt = 1 - t;
        const mt2 = mt * mt;
        const mt3 = mt2 * mt;
        return mt3 * p0 + 3 * mt2 * t * p1 + 3 * mt * t2 * p2 + t3 * p3;
    }

    function getSourcePortAt(mx, my) {
        for (const s of sources) {
            const pos = nodePositions[s.id];
            if (!pos) continue;
            const px = pos.x + nodeW;
            const py = pos.y + NODE_H / 2;
            if (Math.sqrt((mx - px) ** 2 + (my - py) ** 2) < portHit()) {
                return s;
            }
        }
        return null;
    }

    function getSinkPortAt(mx, my) {
        for (const s of sinks) {
            const pos = nodePositions[s.id];
            if (!pos) continue;
            const px = pos.x;
            const py = pos.y + NODE_H / 2;
            if (Math.sqrt((mx - px) ** 2 + (my - py) ** 2) < portHit()) {
                return s;
            }
        }
        return null;
    }

    function getMousePos(e) {
        const rect = canvas.getBoundingClientRect();
        return { x: e.clientX - rect.left, y: e.clientY - rect.top };
    }

    function hitsSomething(x, y) {
        return !!(getSourcePortAt(x, y) || getSinkPortAt(x, y) || getCableAt(x, y) || getNodeAt(x, y));
    }

    // The menu a long-press opens closes on the next outside click; make sure
    // the lifting finger cannot be that click.
    function swallowNextClick() {
        const swallow = ev => { ev.stopPropagation(); ev.preventDefault(); };
        window.addEventListener('click', swallow, { capture: true, once: true });
        setTimeout(() => window.removeEventListener('click', swallow, true), 800);
    }

    function cancelLongPress() {
        if (longPressTimer) clearTimeout(longPressTimer);
        longPressTimer = null;
    }

    // Event handlers
    function onTouchStart(e) {
        if (e.touches.length !== 1) return;  // leave pinch-zoom to the browser
        pointerType = 'touch';
        const t = e.touches[0];
        const { x, y } = getMousePos(t);
        if (hitsSomething(x, y)) e.preventDefault();  // no scroll, no emulated mouse
    }

    function onPointerDown(e) {
        if (!e.isPrimary) return;
        pointerType = e.pointerType || 'mouse';
        if (pointerType === 'mouse' && e.button !== 0) return;  // right-click → onContextMenu
        const { x, y } = getMousePos(e);
        longPressFired = false;
        emptyTap = false;

        if (isTouch()) {
            pressClient = { x, y, cx: e.clientX, cy: e.clientY };
            cancelLongPress();
            longPressTimer = setTimeout(() => {
                longPressTimer = null;
                longPressFired = true;
                pendingCable = null;
                dragTarget = null;
                emptyTap = false;
                draw();
                swallowNextClick();
                fireContext(pressClient.x, pressClient.y, pressClient.cx, pressClient.cy);
            }, LONG_PRESS_MS);
        }

        // Check if clicking a source port (start cable)
        const srcPort = getSourcePortAt(x, y);
        if (srcPort) {
            const pos = nodePositions[srcPort.id];
            pendingCable = {
                sourceId: srcPort.id,
                x1: pos.x + nodeW,
                y1: pos.y + NODE_H / 2,
                x2: x,
                y2: y
            };
            canvas.setPointerCapture(e.pointerId);
            return;
        }

        // Check if clicking a cable
        const cable = getCableAt(x, y);
        if (cable) {
            selectedCable = cable.id;
            selectedNode = null;
            draw();
            // Dispatch event for side panel
            canvas.dispatchEvent(new CustomEvent('cable-selected', { detail: cable }));
            if (isTouch()) {
                const now = Date.now();
                if (lastCableTap.id === cable.id && now - lastCableTap.t < DOUBLE_TAP_MS) {
                    cancelLongPress();
                    lastCableTap = { id: null, t: 0 };
                    canvas.dispatchEvent(new CustomEvent('cable-edit', { detail: cable }));
                } else {
                    lastCableTap = { id: cable.id, t: now };
                }
            }
            return;
        }

        // Check if clicking a node (start drag or shift-select)
        const node = getNodeAt(x, y);
        if (node) {
            const isSink = sinks.some(s => s.id === node.id);
            if (e.shiftKey && isSink && node.type !== 'group') {
                if (selectedNodes.has(node.id)) selectedNodes.delete(node.id);
                else selectedNodes.add(node.id);
                selectedCable = null;
                draw();
                canvas.dispatchEvent(new CustomEvent('selection-changed', {
                    detail: { ids: [...selectedNodes] }
                }));
                return;
            }
            dragTarget = node;
            dragMoved = false;
            dragStartPos = { x: x, y: y };
            const pos = nodePositions[node.id];
            dragOffset = { x: x - pos.x, y: y - pos.y };
            selectedCable = null;
            canvas.setPointerCapture(e.pointerId);
            draw();
            return;
        }

        // Empty space. A touch here may be the start of a page scroll, so
        // only deselect once it ends as a tap.
        if (isTouch()) {
            emptyTap = true;
            return;
        }
        deselectAll();
    }

    function deselectAll() {
        selectedCable = null;
        selectedNode = null;
        selectedNodes.clear();
        draw();
        canvas.dispatchEvent(new CustomEvent('cable-selected', { detail: null }));
        canvas.dispatchEvent(new CustomEvent('node-clicked', { detail: null }));
        canvas.dispatchEvent(new CustomEvent('selection-changed', { detail: { ids: [] } }));
    }

    function onPointerMove(e) {
        if (!e.isPrimary) return;
        const { x, y } = getMousePos(e);

        if (longPressTimer && pressClient) {
            const dx = x - pressClient.x, dy = y - pressClient.y;
            if (dx * dx + dy * dy > DRAG_THRESHOLD * DRAG_THRESHOLD * 4) {
                cancelLongPress();
                emptyTap = false;
            }
        }

        if (pendingCable) {
            pendingCable.x2 = x;
            pendingCable.y2 = y;
            draw();
            return;
        }

        if (dragTarget) {
            const dx = x - dragStartPos.x;
            const dy = y - dragStartPos.y;
            if (!dragMoved && (dx * dx + dy * dy) < DRAG_THRESHOLD * DRAG_THRESHOLD) {
                // Haven't moved past threshold yet - don't start dragging
                return;
            }
            dragMoved = true;
            cancelLongPress();
            const pos = { x: x - dragOffset.x, y: y - dragOffset.y };
            clampOnCanvas(pos);
            nodePositions[dragTarget.id] = pos;
            draw();
            return;
        }

        if (e.pointerType !== 'mouse') return;  // hover is a mouse thing

        // Hover detection for cables
        const cable = getCableAt(x, y);
        const newHover = cable ? cable.id : null;
        if (newHover !== hoveredCable) {
            hoveredCable = newHover;
            draw();
        }

        // Cursor for interactive elements
        if (getSourcePortAt(x, y) || getSinkPortAt(x, y)) {
            canvas.style.cursor = 'crosshair';
        } else if (hoveredCable) {
            canvas.style.cursor = 'pointer';
        } else if (getNodeAt(x, y)) {
            canvas.style.cursor = 'grab';
        } else {
            canvas.style.cursor = 'default';
        }
    }

    function onPointerUp(e) {
        if (!e.isPrimary) return;
        cancelLongPress();
        if (canvas.hasPointerCapture(e.pointerId)) canvas.releasePointerCapture(e.pointerId);
        if (longPressFired) {
            longPressFired = false;
            return;
        }

        if (emptyTap) {
            emptyTap = false;
            deselectAll();
            return;
        }

        if (dragTarget) {
            const clicked = dragTarget;
            dragTarget = null;
            if (dragMoved) {
                savePositions();
            } else if (!e.shiftKey) {
                selectedNode = clicked.id;
                selectedCable = null;
                const isSink = sinks.some(s => s.id === clicked.id);
                if (isSink && clicked.type !== 'group') {
                    selectedNodes.clear();
                    selectedNodes.add(clicked.id);
                } else {
                    selectedNodes.clear();
                }
                draw();
                canvas.dispatchEvent(new CustomEvent('node-clicked', { detail: clicked }));
                canvas.dispatchEvent(new CustomEvent('selection-changed', {
                    detail: { ids: [...selectedNodes] }
                }));
            }
            return;
        }

        if (pendingCable) {
            const { x, y } = getMousePos(e);
            const sinkPort = getSinkPortAt(x, y);
            if (sinkPort) {
                // Create route via the existing modal
                canvas.dispatchEvent(new CustomEvent('create-route', {
                    detail: {
                        sourceId: pendingCable.sourceId,
                        sinkId: sinkPort.id
                    }
                }));
            }
            pendingCable = null;
            canvas.style.cursor = 'default';
            draw();
        }
    }

    function onPointerCancel(e) {
        // The browser took the gesture over (a scroll or zoom).
        cancelLongPress();
        emptyTap = false;
        longPressFired = false;
        if (dragTarget && dragMoved) savePositions();
        dragTarget = null;
        pendingCable = null;
        draw();
    }

    function onDblClick(e) {
        const { x, y } = getMousePos(e);
        const cable = getCableAt(x, y);
        if (cable) {
            canvas.dispatchEvent(new CustomEvent('cable-edit', { detail: cable }));
        }
    }

    function onContextMenu(e) {
        e.preventDefault();
        e.stopPropagation();
        // A touch long-press is handled by our own timer (it also covers
        // nodes, where the touch was claimed and no native menu fires).
        if (isTouch()) return;
        const { x, y } = getMousePos(e);
        fireContext(x, y, e.clientX, e.clientY);
    }

    function fireContext(x, y, clientX, clientY) {
        const cable = getCableAt(x, y);
        if (cable) {
            canvas.dispatchEvent(new CustomEvent('cable-context', {
                detail: { route: cable, x: clientX, y: clientY }
            }));
            return;
        }
        const node = getNodeAt(x, y);
        if (node) {
            canvas.dispatchEvent(new CustomEvent('node-context', {
                detail: { node: node, x: clientX, y: clientY, canvasX: x, canvasY: y }
            }));
            return;
        }
        // Right-click on empty space
        canvas.dispatchEvent(new CustomEvent('canvas-context', {
            detail: { x: clientX, y: clientY, canvasX: x, canvasY: y }
        }));
    }

    function updateRouteData(newRoutes) {
        routes = newRoutes;
        draw();
    }

    function resetLayout() {
        nodePositions = {};
        localStorage.removeItem(storageKey);
        autoLayout();
        draw();
    }

    function updateSourceData(newSources) {
        sources = newSources;
        autoLayout();
        resizeCanvas();
    }

    function updateSinkData(newSinks) {
        sinks = newSinks;
        autoLayout();
        resizeCanvas();
    }

    function getSelectedCable() {
        return selectedCable;
    }

    function getSelectedNode() {
        return selectedNode;
    }

    function getSelectedNodes() {
        return [...selectedNodes];
    }

    function clearSelection() {
        selectedNodes.clear();
        draw();
    }

    return {
        init,
        draw,
        updateRouteData,
        updateSourceData,
        updateSinkData,
        resetLayout,
        resizeCanvas,
        getSelectedCable,
        getSelectedNode,
        getSelectedNodes,
        clearSelection
    };
})();
