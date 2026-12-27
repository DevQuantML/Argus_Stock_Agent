'use strict';

/* privacy.js — fills in /privacy. The page has no words of its own, so it cannot
   say something else than the sign-in screen and PROFILE do. */

import { ACCOUNT_PRIVACY, DISCLAIMER, PRIVACY_NOTE, VISITOR_PRIVACY } from './copy.js?v=49';

const $ = (id) => document.getElementById(id);

for (const [id, lines] of [['pv-account', ACCOUNT_PRIVACY], ['pv-visitor', VISITOR_PRIVACY]]) {
  $(id).append(...lines.map((text) => {
    const li = document.createElement('li');
    li.textContent = text;
    return li;
  }));
}
$('pv-request').textContent = PRIVACY_NOTE;
$('pv-disc').textContent = DISCLAIMER;
