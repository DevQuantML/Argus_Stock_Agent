'use strict';

/* privacy.js — fills in /privacy. The page has no words of its own, so it cannot
   say something else than the sign-in screen and PROFILE do. */

import { ACCOUNT_PRIVACY, DISCLAIMER, PRIVACY_NOTE, VISITOR_PRIVACY } from './copy.js?v=49';

const $ = (id) => document.getElementById(id);

$('pv-account').append(...ACCOUNT_PRIVACY.map((text) => {
  const li = document.createElement('li');
  li.textContent = text;
  return li;
}));
$('pv-request').textContent = PRIVACY_NOTE;
$('pv-visitor').textContent = VISITOR_PRIVACY;
$('pv-disc').textContent = DISCLAIMER;
