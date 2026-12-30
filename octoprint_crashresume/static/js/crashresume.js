/* Sidebar panel for Crash Resume. All decisions are made by the plugin's API; this only shows them. */
$(function () {
    function CrashResumeViewModel(parameters) {
        var self = this;
        self.loginState = parameters[0];
        self.access = parameters[1];
        self.printerState = parameters[2];

        self.pending = ko.observable(null);
        self.plan = ko.observable(null);
        self.busy = ko.observable(false);
        self.error = ko.observable("");
        self.acknowledged = ko.observable(false);
        self.secondsLeft = ko.observable(0);
        self.timer = null;
        self.expiresAt = 0;
        self.asked = false; // show a refusal only if this page asked for it, not one from an earlier print

        self.name = ko.pureComputed(function () {
            return self.pending() ? self.pending().name : "";
        });
        self.stoppedText = ko.pureComputed(function () {
            var p = self.pending();
            return p && p.last_ts ? gettext("Last line sent") + ": " + formatDate(p.last_ts) : "";
        });
        self.ready = ko.pureComputed(function () {
            return self.printerState.isReady() && !self.printerState.isPrinting();
        });
        self.panelVisible = ko.pureComputed(function () {
            return (
                self.pending() !== null &&
                self.loginState.hasPermissionKo(self.access.permissions.PRINT)() &&
                !self.printerState.isPrinting() &&
                !self.printerState.isPaused()
            );
        });
        self.canResume = ko.pureComputed(function () {
            var p = self.plan();
            return !!p && self.ready() && (!p.warnings.length || self.acknowledged());
        });

        self.schedule = function (ms) {
            clearTimeout(self.timer);
            self.timer = setTimeout(self.tick, ms);
        };

        self.tick = function () {
            if (self.plan() && !self.busy()) {
                self.secondsLeft(Math.max(0, Math.ceil((self.expiresAt - Date.now()) / 1000)));
                if (self.secondsLeft() > 0) return self.schedule(1000);
                self.plan(null);
                self.error(gettext("The check has expired. Check again."));
                return;
            }
            self.refresh();
        };

        self.refresh = function () {
            if (!self.loginState.hasPermission(self.access.permissions.PRINT)) {
                self.pending(null);
                self.plan(null);
                return;
            }
            OctoPrint.simpleApiGet("crashresume").done(self.update);
        };

        self.update = function (data) {
            var a = data.awaiting_confirmation;
            var last = data.last_result;
            self.pending(data.pending);
            self.busy(data.busy);
            if (data.busy) return self.schedule(1000);

            if (a && a.token) {
                if (!self.plan() || self.plan().token !== a.token) self.acknowledged(false);
                self.error("");
                self.expiresAt = Date.now() + a.expires_in * 1000;
                self.secondsLeft(Math.ceil(a.expires_in));
                self.plan({
                    token: a.token,
                    percent: a.percent,
                    lineno: a.lineno,
                    warnings: a.warnings,
                    reheat: a.reheat,
                    position: _.map(a.observed.slice(0, 3), function (v, i) {
                        return "XYZ"[i] + v.toFixed(2);
                    }).join(" ")
                });
                self.schedule(1000);
            } else {
                self.plan(null);
                if (self.asked && last && last.ok === false) self.error(last.reason);
            }
        };

        self.command = function (name, payload) {
            self.asked = true;
            self.error("");
            self.busy(true);
            return OctoPrint.simpleApiCommand("crashresume", name, payload || {})
                .done(function () {
                    self.schedule(500);
                })
                .fail(function (xhr) {
                    self.busy(false);
                    self.plan(null);
                    self.error(xhr.responseText || gettext("Request failed"));
                });
        };

        self.check = function () {
            self.plan(null);
            self.command("resume");
        };

        self.resume = function () {
            if (!self.canResume()) return;
            self.command("confirm", {
                token: self.plan().token,
                acknowledge: self.acknowledged()
            });
        };

        self.discard = function () {
            showConfirmationDialog({
                title: gettext("Discard the interrupted print?"),
                message: gettext("It can then no longer be resumed. The file itself is kept."),
                question: "",
                proceed: gettext("Discard"),
                onproceed: function () {
                    self.command("discard");
                }
            });
        };

        self.onDataUpdaterPluginMessage = function (plugin, data) {
            if (plugin !== "crashresume") return;
            if (data.ok === true && data.awaiting_first_line) {
                new PNotify({
                    title: gettext("Resuming the print"),
                    text: gettext("Stay next to the printer and watch the first minutes."),
                    type: "success"
                });
            }
            self.schedule(300);
        };

        self.onStartupComplete = self.onServerReconnect = self.onUserPermissionsChanged = self.refresh;
        // the plugin handles these events too: give it a moment first
        self.onEventConnected = self.onEventDisconnected = function () {
            self.schedule(1500);
        };
        self.onEventPrintStarted = function () {
            self.asked = false;
            self.error("");
            self.schedule(1500);
        };
        self.onEventPrintDone = self.onEventPrintFailed = self.onEventPrintCancelled = self.onEventConnected;
    }

    OCTOPRINT_VIEWMODELS.push({
        construct: CrashResumeViewModel,
        dependencies: ["loginStateViewModel", "accessViewModel", "printerStateViewModel"],
        elements: ["#sidebar_plugin_crashresume_wrapper"]
    });
});
