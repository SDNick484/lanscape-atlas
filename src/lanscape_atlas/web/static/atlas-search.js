/* lanscape-atlas: the search combobox shared by the Topology and Floor plan pages
 * (plain ES2017, no libraries, no build step). Loaded with `defer` before the page
 * scripts; exposes Atlas.combobox(config).
 *
 * Typing queries the server after `delay` ms (default 200); ArrowDown / ArrowUp move
 * through the results, Enter (or a mousedown on one) picks it, Escape closes the list,
 * blur closes it. An answer to an older query is ignored. Names and tags are untrusted
 * and only ever set as textContent.
 *
 * config:
 *   input, list        the <input> and the <ul> (role=listbox) next to it
 *   idPrefix           ids for the options: idPrefix + 0, idPrefix + 1, ...
 *   search(q)          -> Promise of an array of results; a rejection closes the list
 *   option(result, n)  -> null (skip it) or {name, tag, attrs, value}: the option's
 *                         text, its muted tag (may be empty), the attributes to set
 *                         (data-*), and what onPick gets back
 *   onPick(value, ev)  a result was picked; ev is the keydown or mousedown event
 *   onEmpty()          optional: the query was emptied (the list closes)
 *   onError(err)       optional: search() rejected for the current query
 *   onActive(value)    optional: the highlighted option changed
 *   onResults(first)   optional: results were shown; first is the top one's value or null
 *   onInput()          optional: the input changed
 *   delay              optional debounce in ms
 * Returns {close, run}.
 */
(function () {
  "use strict";

  var Atlas = (window.Atlas = window.Atlas || {});

  Atlas.combobox = function (cfg) {
    var input = cfg.input, list = cfg.list;
    var delay = cfg.delay === undefined ? 200 : cfg.delay;
    var timer = null;
    var seq = 0;
    var active = -1;
    var values = []; // the shown options' values, in order

    // Only real options: the "No matches" row is a presentation item, not an option.
    function options() { return list.querySelectorAll("[role=option]"); }

    function close() {
      list.hidden = true;
      active = -1;
      input.setAttribute("aria-expanded", "false");
      input.removeAttribute("aria-activedescendant");
    }

    function setActive(i) {
      var opts = options();
      if (!opts.length) {
        return;
      }
      active = (i + opts.length) % opts.length;
      for (var k = 0; k < opts.length; k += 1) {
        opts[k].setAttribute("aria-selected", k === active ? "true" : "false");
      }
      input.setAttribute("aria-activedescendant", opts[active].id);
      opts[active].scrollIntoView({ block: "nearest" });
      if (cfg.onActive) { cfg.onActive(values[active]); }
    }

    function pick(value, ev) {
      close();
      cfg.onPick(value, ev);
    }

    function build(opt, n, value) {
      var li = document.createElement("li");
      li.id = cfg.idPrefix + n;
      li.setAttribute("role", "option");
      li.setAttribute("aria-selected", "false");
      Object.keys(opt.attrs || {}).forEach(function (k) { li.setAttribute(k, String(opt.attrs[k])); });
      var nameEl = document.createElement("span");
      nameEl.textContent = opt.name;
      li.appendChild(nameEl);
      if (opt.tag) {
        var tag = document.createElement("span");
        tag.className = "muted";
        tag.textContent = " " + opt.tag;
        li.appendChild(tag);
      }
      // mousedown, not click: runs before the input's blur can close the list.
      li.addEventListener("mousedown", function (ev) {
        ev.preventDefault();
        pick(value, ev);
      });
      return li;
    }

    function show(results) {
      while (list.firstChild) {
        list.removeChild(list.firstChild);
      }
      active = -1;
      values = [];
      input.removeAttribute("aria-activedescendant");
      var n = 0;
      results.forEach(function (r) {
        var opt = r && typeof r === "object" ? cfg.option(r, n) : null;
        if (opt) {
          list.appendChild(build(opt, n, opt.value));
          values.push(opt.value);
          n += 1;
        }
      });
      if (!n) {
        var none = document.createElement("li");
        none.className = "muted";
        none.setAttribute("role", "presentation");
        none.textContent = "No matches";
        list.appendChild(none);
      }
      list.hidden = false;
      input.setAttribute("aria-expanded", "true");
      if (cfg.onResults) { cfg.onResults(n ? values[0] : null); }
    }

    function run() {
      timer = null;
      var q = input.value.trim();
      var mine = ++seq;
      if (!q) {
        close();
        if (cfg.onEmpty) { cfg.onEmpty(); }
        return;
      }
      cfg.search(q).then(function (data) {
        if (mine === seq) { // ignore answers to older queries
          show(Array.isArray(data) ? data : []);
        }
      }).catch(function (err) {
        if (mine === seq) {
          close();
          if (cfg.onError) { cfg.onError(err); }
        }
      });
    }

    input.addEventListener("input", function () {
      if (cfg.onInput) { cfg.onInput(); }
      if (timer !== null) {
        clearTimeout(timer);
      }
      timer = setTimeout(run, delay);
    });

    input.addEventListener("keydown", function (ev) {
      var open = !list.hidden;
      if (ev.key === "ArrowDown") {
        ev.preventDefault();
        if (!open && input.value.trim()) {
          run();
          return;
        }
        setActive(active + 1);
      } else if (ev.key === "ArrowUp") {
        ev.preventDefault();
        setActive(active < 0 ? -1 : active - 1);
      } else if (ev.key === "Enter") {
        ev.preventDefault();
        if (open && values.length) {
          pick(values[active >= 0 ? active : 0], ev);
        }
      } else if (ev.key === "Escape") {
        if (open) {
          ev.preventDefault();
          close();
        }
      }
    });

    input.addEventListener("blur", close);

    return { close: close, run: run };
  };
})();
