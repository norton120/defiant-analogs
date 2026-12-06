"""
AvNav plugin: minimum-depth alarm tied to the anchor watch.

The minimum depth belongs to one anchoring. It is set from the viewer
(plugin.mjs) when an anchor watch starts, and dropped when the anchor watch
stops or is restarted at a different spot. While it is set, depth below the
minimum for `delay` seconds raises the AvNav alarm "depth", which runs
`command` (the Klaxon) with the argument "depth". The alarm latches like the
anchor alarm: it runs until someone stops it, and only re-arms after the depth
has come back `hysteresis` metres above the minimum (or the minimum changes).

Anchor watch state is read from AvNav's saved leg (routes/currentLeg.json):
an anchor watch is a leg with anchorDistance and a `from` position.
"""
import json
import os
import threading
import time


class Plugin(object):
    ALARM = 'depth'
    ALARM_NODATA = 'depthData'
    STATE_FILE = 'state.json'
    RESET_AFTER = 10  # s above the minimum before the below-timer restarts
    CONFIG = [
        {'name': 'depthKey', 'default': 'gps.depthBelowTransducer',
         'description': 'AvNav store key of the depth to check (the same value the dialog shows)'},
        {'name': 'delay', 'default': '30', 'type': 'NUMBER',
         'description': 'seconds the depth must stay below the minimum before the alarm goes off'},
        {'name': 'hysteresis', 'default': '0.3', 'type': 'FLOAT',
         'description': 'after the alarm is stopped, depth must rise this many metres above the minimum to re-arm'},
        {'name': 'noDataAfter', 'default': '60', 'type': 'NUMBER',
         'description': 'seconds without depth data (while armed) before a depthData alarm (info, no Klaxon)'},
        {'name': 'command', 'default': 'klaxon',
         'description': 'AvNav command run for the depth alarm (empty: default alarm sound)'},
    ]

    @classmethod
    def pluginInfo(cls):
        return {
            'description': 'minimum depth alarm while the anchor watch is active',
            'config': cls.CONFIG,
            'data': [],
        }

    def __init__(self, api):
        self.api = api
        self.lock = threading.Lock()
        self.stateFile = os.path.join(os.path.dirname(os.path.abspath(__file__)), self.STATE_FILE)
        self.legFile = os.path.join(api.getDataDir(), 'routes', 'currentLeg.json')
        self.state = self._loadState()  # minDepth, anchor, lastMinDepth, prompted
        self.anchor = None              # current anchor watch: {'lat','lon','radius'} or None
        self.legMtime = None
        self.depth = None
        self.lastDepthTime = time.monotonic()
        self.belowSince = None
        self.aboveSince = None
        self.raised = False             # our depth alarm is running
        self.acked = False              # stopped by a user, wait for recovery before re-arming
        self.noDataRaised = False
        self.api.registerRequestHandler(self.handleApiRequest)
        self.api.registerEditableParameters(self.CONFIG, self.changeConfig)
        self.api.registerRestart(self.stop)

    # ---- config / state -------------------------------------------------
    def changeConfig(self, values):
        self.api.saveConfigValues(values)

    def cfg(self, name, conv=str):
        default = next(c['default'] for c in self.CONFIG if c['name'] == name)
        v = self.api.getConfigValue(name, default)
        try:
            return conv(v)
        except (TypeError, ValueError):
            return conv(default)

    def _loadState(self):
        try:
            with open(self.stateFile) as f:
                return json.load(f)
        except Exception:
            return {}

    def _saveState(self):
        tmp = self.stateFile + '.tmp'
        try:
            with open(tmp, 'w') as f:
                json.dump(self.state, f)
            os.replace(tmp, self.stateFile)
        except Exception as e:
            self.api.error("unable to save state: %s", str(e))

    @staticmethod
    def _sameAnchor(a, b):
        if not a or not b:
            return False
        return abs(a['lat'] - b['lat']) < 1e-6 and abs(a['lon'] - b['lon']) < 1e-6

    # ---- anchor watch ---------------------------------------------------
    def _readAnchor(self):
        try:
            mtime = os.path.getmtime(self.legFile)
        except OSError:
            return None
        if mtime == self.legMtime:
            return self.anchor
        try:
            with open(self.legFile) as f:
                leg = json.load(f)
        except Exception:
            return self.anchor  # mid-write: keep the previous value
        self.legMtime = mtime
        frm = leg.get('from') or {}
        dist = leg.get('anchorDistance')
        if dist is None or frm.get('lat') is None or frm.get('lon') is None:
            return None
        return {'lat': float(frm['lat']), 'lon': float(frm['lon']), 'radius': float(dist)}

    def _updateAnchor(self):
        anchor = self._readAnchor()
        with self.lock:
            self.anchor = anchor
            if anchor is None:
                if self.state.get('anchor') is not None:
                    self.api.log("anchor watch off, depth alarm disarmed")
                    self.state['anchor'] = None
                    self.state['minDepth'] = None
                    self.state['prompted'] = False
                    self._saveState()
                return
            if not self._sameAnchor(anchor, self.state.get('anchor')):
                self.api.log("new anchor watch at %.6f,%.6f, waiting for a minimum depth",
                             anchor['lat'], anchor['lon'])
                self.state['anchor'] = {'lat': anchor['lat'], 'lon': anchor['lon']}
                self.state['minDepth'] = None
                self.state['prompted'] = False
                self._resetAlarmState()
                self._saveState()

    # ---- alarms ---------------------------------------------------------
    def _runningAlarms(self):
        try:
            return set(a.get('alarm') for a in self.api.getRunningAlarms())
        except Exception:
            return set()

    def _resetAlarmState(self):
        if self.raised:
            self.api.clearAlarm(self.ALARM)
        self.raised = False
        self.acked = False
        self.belowSince = None
        self.aboveSince = None

    def _check(self):
        now = time.monotonic()
        try:
            v = self.api.getSingleValue(self.cfg('depthKey'))
            depth = float(v) if v is not None else None
        except (TypeError, ValueError):
            depth = None
        running = self._runningAlarms()
        with self.lock:
            self.depth = depth
            if depth is not None:
                self.lastDepthTime = now
            minDepth = self.state.get('minDepth')
            armed = self.anchor is not None and minDepth is not None
            if self.raised and self.ALARM not in running:
                # someone stopped it
                self.raised = False
                self.acked = True
                self.api.log("depth alarm stopped by user")
            if not armed:
                self._resetAlarmState()
                if self.noDataRaised:
                    self.api.clearAlarm(self.ALARM_NODATA)
                    self.noDataRaised = False
                self.api.setStatus('NMEA', 'idle (no anchor watch)' if self.anchor is None
                                   else 'anchor watch on, no minimum depth set')
                return
            # depth data watchdog
            if depth is None:
                if not self.noDataRaised and now - self.lastDepthTime >= self.cfg('noDataAfter', float):
                    self.api.startAlarm(self.ALARM_NODATA, defaultCategory='info',
                                        message='Anchor depth alarm: no depth data')
                    self.noDataRaised = True
                self.belowSince = None
                self.api.setStatus('ERROR', 'armed at %.1f m, no depth data' % minDepth)
                return
            if self.noDataRaised:
                self.api.clearAlarm(self.ALARM_NODATA)
                self.noDataRaised = False
            if self.acked and depth >= minDepth + self.cfg('hysteresis', float):
                self.acked = False
            if depth < minDepth:
                self.aboveSince = None
                if self.belowSince is None:
                    self.belowSince = now
                if not self.raised and not self.acked and now - self.belowSince >= self.cfg('delay', float):
                    cmd = self.cfg('command').strip() or None
                    self.api.startAlarm(self.ALARM, defaultCategory='critical',
                                        message='Depth %.1f m, below the minimum of %.1f m' % (depth, minDepth),
                                        command=cmd, parameter=self.ALARM if cmd else None)
                    self.raised = True
                    self.api.log("depth alarm: %.2f m < %.2f m", depth, minDepth)
            else:
                # waves: only a sustained recovery restarts the delay
                if self.aboveSince is None:
                    self.aboveSince = now
                if now - self.aboveSince >= self.RESET_AFTER:
                    self.belowSince = None
            self.api.setStatus('NMEA', 'armed: %.1f m minimum, depth %.1f m%s' % (
                minDepth, depth, ' ALARM' if self.raised else ''))

    # ---- lifecycle ------------------------------------------------------
    def stop(self):
        pass

    def run(self):
        self.api.log("started, leg file %s", self.legFile)
        while not self.api.shouldStopMainThread():
            try:
                self._updateAnchor()
                self._check()
            except Exception as e:
                self.api.error("check failed: %s", str(e))
            self.api.sleep(1)
        with self.lock:
            self._resetAlarmState()
            if self.noDataRaised:
                self.api.clearAlarm(self.ALARM_NODATA)

    # ---- API for plugin.mjs ---------------------------------------------
    def _status(self):
        minDepth = self.state.get('minDepth')
        return {
            'status': 'OK',
            'anchorActive': self.anchor is not None,
            'anchor': self.anchor,
            'minDepth': minDepth,
            'lastMinDepth': self.state.get('lastMinDepth'),
            'needsPrompt': self.anchor is not None and minDepth is None and not self.state.get('prompted'),
            'depth': self.depth,
            'alarm': self.raised,
            'delay': self.cfg('delay', float),
        }

    def handleApiRequest(self, url, handler, args):
        def arg(name):
            v = args.get(name) if args else None
            if isinstance(v, list):
                v = v[0] if v else None
            return v

        with self.lock:
            if url == 'status':
                return self._status()
            if url == 'set':
                if self.anchor is None:
                    return {'status': 'no anchor watch active'}
                raw = arg('minDepth')
                if raw in (None, ''):
                    minDepth = None
                else:
                    try:
                        minDepth = round(float(raw), 2)
                    except ValueError:
                        return {'status': 'invalid minDepth %s' % raw}
                    if minDepth <= 0:
                        return {'status': 'minDepth must be > 0'}
                self.state['minDepth'] = minDepth
                if minDepth is not None:
                    self.state['lastMinDepth'] = minDepth
                self.state['prompted'] = True
                self._resetAlarmState()
                self._saveState()
                self.api.log("minimum depth set to %s", minDepth)
                return self._status()
            if url == 'dismiss':
                self.state['prompted'] = True
                self._saveState()
                return self._status()
        return {'status': 'unknown request %s' % url}
