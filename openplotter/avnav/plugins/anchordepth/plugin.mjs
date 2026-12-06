/* Anchor depth alarm: viewer side.
 * - asks for a minimum depth when an anchor watch starts (any open AvNav screen;
 *   the prompt closes everywhere once one screen answers)
 * - a button on the map page (visible while anchored) to change it at any time
 * The server side (plugin.py) does the checking and raises the "depth" alarm. */
export default (api) => {
    const base = new URL(api.getBaseUrl().replace(/\/?$/, '/'), window.location.href);
    const STATUS_KEY = api.getStoreBaseKey() + '.status';
    const POLL_MS = 3000;
    const DIALOG_CLASS = 'anchorDepthDialog';
    let status = undefined;
    let closePrompt = undefined;   // close function of an open prompt
    let promptFor = undefined;     // anchor the open prompt belongs to

    const request = async (path, params) => {
        const url = new URL('api/' + path, base);
        if (params) Object.entries(params).forEach(([k, v]) => url.searchParams.set(k, v));
        const rs = await fetch(url, {cache: 'no-store'});
        const data = await rs.json();
        if (data.status !== 'OK') throw new Error(data.status || 'request failed');
        return data;
    };

    const fmt = (v) => (typeof v === 'number') ? v.toFixed(1) : '--';
    const anchorId = (a) => a ? a.lat.toFixed(6) + ',' + a.lon.toFixed(6) : undefined;

    const update = (st) => {
        status = st;
        api.setStoreData(STATUS_KEY, st);
    };

    const showDepthDialog = async (event, isPrompt) => {
        const st = status || await request('status');
        const initial = st.minDepth ?? st.lastMinDepth ?? undefined;
        const text = 'Current depth: ' + fmt(st.depth) + ' m. ' +
            'Alarm when the depth stays below the minimum for ' + (st.delay ?? 30) + ' s.';
        const send = (params, close) => {
            request('set', params)
                .then((nst) => {
                    update(nst);
                    api.showToast(nst.minDepth != null ?
                        'Depth alarm at ' + fmt(nst.minDepth) + ' m' : 'Depth alarm off');
                    close();
                })
                .catch((e) => api.showToast('Depth alarm: ' + e.message));
        };
        return api.showDialog({
            className: DIALOG_CLASS,
            title: 'Anchor depth alarm',
            text: text,
            parameters: [
                {name: 'minDepth', type: 'FLOAT', displayName: 'Minimum depth (m)'},
            ],
            values: {minDepth: initial},
            buttons: [
                {name: 'off', shortText: 'No alarm', close: false,
                    onClick: (ev, values, close) => send({minDepth: ''}, close)},
                {name: 'ok', shortText: 'Set', close: false,
                    onClick: (ev, values, close) => {
                        const v = parseFloat(values?.minDepth);
                        if (isNaN(v) || v <= 0) {
                            api.showToast('Enter a minimum depth above 0');
                            return;
                        }
                        send({minDepth: v}, close);
                    }},
            ],
            onClose: () => {
                if (isPrompt) {
                    closePrompt = undefined;
                    promptFor = undefined;
                    // closed without an answer: don't ask again for this anchoring
                    if (status?.needsPrompt) request('dismiss').then(update).catch(() => {});
                }
            },
        }, event);
    };

    const poll = async () => {
        let st;
        try {
            st = await request('status');
        } catch (e) {
            return;
        }
        update(st);
        if (closePrompt && !document.querySelector('.' + DIALOG_CLASS)) {
            // AvNav drops open dialogs on a page change (e.g. loading -> map)
            // without calling onClose: ask again
            closePrompt = undefined;
            promptFor = undefined;
        }
        if (st.needsPrompt && !closePrompt) {
            promptFor = anchorId(st.anchor);
            try {
                closePrompt = await showDepthDialog(undefined, true);
            } catch (e) {
                console.log('anchordepth: prompt failed', e);
                promptFor = undefined;
            }
        } else if (closePrompt && (!st.needsPrompt || promptFor !== anchorId(st.anchor))) {
            // answered on another screen, or the anchor watch changed
            const c = closePrompt;
            closePrompt = undefined;
            promptFor = undefined;
            c();
        }
    };

    api.registerUserButton({
        name: 'anchorDepth',
        icon: 'anchordepth.svg',
        shortText: 'Depth',
        longText: 'Anchor depth alarm',
        storeKeys: {watch: 'nav.anchor.watchDistance', st: STATUS_KEY},
        updateFunction: (v) => ({
            visible: v.watch !== undefined && v.watch !== null,
            toggle: !!(v.st && v.st.minDepth != null),
        }),
        toggle: true,
        onClick: (ev) => { showDepthDialog(ev, false).catch((e) => api.showToast(e.message)); },
    }, 'navpage');

    poll();
    const timer = window.setInterval(poll, POLL_MS);
    return () => {
        window.clearInterval(timer);
        if (closePrompt) closePrompt();
    };
};
