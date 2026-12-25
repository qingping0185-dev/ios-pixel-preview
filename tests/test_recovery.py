"""Classify synthetic observations only. No real firmware or device access."""
from pathlib import Path
import hashlib
import sys

import subprocess

model = Path(__file__).with_name('test_caller.py')
baseline = ('caiman', 'synthetic-build', 'A')
required = ('loaded', 'started', 'output_ok', 'visible_once', 'efi_ok', 'caller',
            'android_started', 'boot_completed', 'state_checked')
complete = 'synthetic_match'


def classify(events, observed=None):
    # Deliberately narrow direct-return scenario. A reset or menu is a separate
    # route, even if an Android boot happens later.
    if any(e in events for e in ('reset','write','load_fail','hang','output_error','efi_error')):
        return next(e for e in events if e in ('reset','write','load_fail','hang','output_error','efi_error'))
    if 'menu' in events or 'pause' in events:
        return 'menu' if 'menu' in events else 'pause'
    if 'started' not in events:
        return 'start_unknown'
    if 'visible_once' not in events:
        return 'output_unconfirmed'
    if 'efi_ok' not in events:
        return 'app_return_unknown'
    if 'caller' not in events:
        return 'caller_unknown'
    if 'boot_completed' not in events:
        return 'android_unconfirmed'
    if tuple(events) != required:
        return 'incomplete_or_out_of_order'
    if observed is None or len(observed) != 3:
        return 'state_unknown'
    return complete if observed == baseline else 'different_state'


def check(name, events, expected, observed=None):
    result = classify(events, observed)
    if result != expected:
        raise RuntimeError(f'{name}: {result} != {expected}')
    print('PASS', name, '=>', result)


def main():
    print('Python',sys.version.split()[0],'offline synthetic cases only')
    cases = [
        ('image never loaded',('load_fail',),'load_fail',None),
        ('loaded only',required[:1],'start_unknown',None),
        ('output accepted but unseen',required[:3],'output_unconfirmed',None),
        ('console error despite EFI zero',required[:2]+('output_error','efi_ok','caller'),'output_error',None),
        ('marker but no return',required[:4],'app_return_unknown',None),
        ('hang after marker',required[:4]+('hang',),'hang',None),
        ('application error',required[:4]+('efi_error',),'efi_error',None),
        ('status zero only',required[:5],'caller_unknown',None),
        ('EFI zero and caller only',required[:6],'android_unconfirmed',None),
        ('pause without key',required[:6]+('pause',),'pause',None),
        ('menu after key',required[:6]+('pause','menu'),'menu',None),
        ('reset then Android',required[:6]+('reset',)+required[6:],'reset',baseline),
        ('observed storage write',required+('write',),'write',baseline),
        ('Android started but not complete',required[:7],'android_unconfirmed',None),
        ('missing state comparison',required,'state_unknown',None),
        ('different Android build',required,'different_state',('caiman','other','A')),
        ('different slot',required,'different_state',('caiman',baseline[1],'B')),
        ('out of order',required[:4]+('caller','efi_ok')+required[6:],'incomplete_or_out_of_order',baseline),
        ('duplicate marker',required[:4]+required[3:],'incomplete_or_out_of_order',baseline),
        ('synthetic positive control',required,complete,baseline),
    ]
    for args in cases:
        check(*args)
    for i in range(len(required)):
        missing = required[:i]+required[i+1:]
        if classify(missing,baseline)==complete:
            raise RuntimeError('accepted missing evidence '+required[i])
    print('PASS',len(cases),'cases and',len(required),'single omissions; only artificial positive control matched')
    data = subprocess.check_output([sys.executable, '-I', '-B', model], timeout=30)
    print('input',model.name,hashlib.sha256(data).hexdigest())
    rows = [line.split('\t') for line in data.decode('utf-8-sig').splitlines()
            if line.startswith(('stop_on_return\t','pause_wait\t','enter_menu\t'))]
    if len(rows)!=18:
        raise RuntimeError('unexpected simulation count')
    for policy,app,key,command,status,attempts,ok,owner,android,calls in rows:
        # A simulated marker_ok is never a visible observation. Do not invent
        # an Android event from a caller's exit status or a timeout.
        trace = calls.split(',')
        events = []
        if 'app_entry' not in trace:
            events.append('load_fail')
        else:
            events.extend(('loaded','started'))
            if int(attempts):
                events.append('output_ok' if int(ok) else 'output_error')
            if status=='no_return':
                events.append('hang')
            elif 'return_to_do_bootefi' in trace:
                events.extend(('efi_ok' if status=='EFI_SUCCESS' else 'efi_error','caller'))
        if owner=='pause_wait':
            events.append('pause')
        if 'do_bootmenu' in trace:
            events.append('menu')
        outcome=classify(events)
        if outcome==complete or android!='not_confirmed':
            raise RuntimeError('review unsupported success')
        print('REPLAY',policy,app,key,owner,'=>',outcome)
    print('PASS 18 caller simulations; zero verified Android returns')


if __name__=='__main__':
    main()
