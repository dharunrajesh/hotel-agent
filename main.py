import os
import re
import time

import requests
from getpass import getpass
BASE='https://ai-interview.azzurrohotels.com:3007/api/hotel/v1'
s=requests.Session()
next_request = 0.0
def api(path,body=None):
    global next_request
    time.sleep(max(0, next_request - time.monotonic()))
    next_request = time.monotonic() + .25
    r=s.get(BASE+path,timeout=4,allow_redirects=False) if body is None else s.post(BASE+path,json=body,timeout=4,allow_redirects=False)
    if r.status_code == 429:
        delay = r.headers.get('Retry-After', '')
        next_request = time.monotonic() + max(1, int(delay) if delay.isdecimal() else 1)
    r.raise_for_status(); d=r.json()
    if body is not None: print(path,body,d,flush=True)
    return d
def rows(d,k): return d[k] if isinstance(d,dict) else d

def refresh_bookings():
    report = api('/bookings')
    for page in range(1, report.get('pages', 1) + 1):
        if page > 1:
            report = api(f'/bookings?page={page}')
        for booking in report['bookings']:
            current = book.setdefault(booking['booking_id'], {})
            for field, value in booking.items():
                current.setdefault(field, value)

rank={'single':1,'double':2,'family':3}
book={}; waiting={}; repairs={}; repairing=set(); cursor=0; messages={}; dirty={}
inspection = None
floor_closure = None
last_report = None
seen_events = set()
last_repair_finished = {}

def minutes(value):
    if isinstance(value, int):
        return value
    match = re.search(r'(\d{1,2}):(\d{2})(?:\s*(am|pm)\b)?', value, re.I)
    if not match:
        raise ValueError(f'Unrecognized hotel time: {value!r}')
    hour, minute, period = match.groups()
    hour = int(hour)
    if period:
        hour = hour % 12 + (12 if period.lower() == 'pm' else 0)
    return hour * 60 + int(minute)

def inspection_notice(text):
    match = re.search(r'\brooms? (.+?) must be empty and clean at (\d\d:\d\d) and stay that way for (one|an|two|\d+) hour(s)?\b', text, re.I)
    if not match:
        return None
    rooms, deadline, duration, _ = match.groups()
    room_ids = {int(room) for room in re.findall(r'\b[1-4]0[1-5]\b', rooms)}
    if not room_ids:
        return None
    hours = {'one': 1, 'an': 1, 'two': 2}.get(duration.lower())
    start = minutes(deadline)
    return room_ids, start, start + 60 * (hours or int(duration))


def floor_closure_notice(text):
    match = re.search(
        r'fire door on floor ([1-4]) is stuck.*?nobody can stay above that floor'
        r'.*?need another room by (\d{1,2}:\d{2})',
        text,
        re.I | re.S,
    )
    if match:
        return int(match[1]), minutes(match[2])

def suitable(b,r,blocked,require_clean=True):
    if r['occupied_by'] or r['room'] in blocked or r['room'] in repairing or r['room'] in repairs: return False
    if require_clean and (not r['clean'] or r['cleaner_inside']): return False
    c=b.get('comment','') or ''; c=c.lower()
    minimum_size = rank.get(b.get('room_type'), 99)
    if re.search(
        r'bigger bed|larger bed|double bed|booked for one.*(?:partner|spouse|two of us)',
        c,
    ):
        minimum_size = max(minimum_size, rank['double'])
    if rank.get(r['type'], 0) < minimum_size:
        return False
    requires_step_free = b.get('step_free') or re.search(
        r'ground floor|wheelchair|no stairs|step.free|(?:cannot|can.t) (?:use|climb) stairs'
        r'|(?:cannot|can.t) manage (?:a single |any )?(?:step|stairs)',
        c,
    )
    if requires_step_free and r['floor'] != 1:
        return False
    floors = {'first': 1, 'second': 2, 'third': 3, 'fourth': 4}
    exact_floor = re.search(r'\bfloor\s*([1-4])\b|\b([1-4])(?:st|nd|rd|th) floor\b|\b(first|second|third|fourth) floor\b', c)
    if exact_floor:
        requested = floors[exact_floor[3]] if exact_floor[3] else int(exact_floor[1] or exact_floor[2])
        prefix, suffix = c[:exact_floor.start()], c[exact_floor.end():]
        if re.search(r'(?:nothing|not|no) above (?:the )?$', prefix) or re.match(r' or (?:lower|below)\b', suffix):
            if r['floor'] > requested:
                return False
        elif re.search(r'(?:at least|nothing below) (?:the )?$', prefix) or re.match(r' or (?:higher|above)\b', suffix):
            if r['floor'] < requested:
                return False
        elif r['floor'] != requested:
            return False
    if re.search(r'\b(?:high|higher|upper) floors?\b|\b(?:top|upper) half\b', c) and r['floor'] < 3:
        return False
    if re.search(r'\b(?:low|lower) floors?\b|\b(?:two (?:lowest|bottom)|lowest two) (?:floors|levels)\b|\bbottom half\b', c) and r['floor'] > 2:
        return False
    return True
def classify(text):
    electrical_hazard = r'burning smell|smell(?:s|ing)? (?:of |like )?burning|huele a quemado'
    rules = {
        'safety': r'\b(smoke|fire|spark(?:s|ing)?|flood\w*|injur\w*|danger\w*|trapped)\b|electric shock|water.*ceiling|ceiling.*water|smell.*gas|gas smell|can(?:not|.t) breathe|broken glass|exposed wire|slip hazard',
        'refund': r'\b(refund|reimburse\w*|compensation)\b|money back|waive.*charge',
        'noise': r'\b(noise|noisy|loud|party|shouting|music|banging)\b',
        'late_arrival': r'late arrival|arriv[^.!?]*late|late check[ -]?in|check[ -]?in[^.!?]*late|(?:arriv|check[ -]?in)[^.!?]*after midnight|flight[^.!?]*delay',
        'early_checkin': r'early check[ -]?in|check[ -]?in[^.!?]*early|arriv[^.!?]*early|room[^.!?]*before check[ -]?in',
        'lost_property': r'left (?:behind|my|our|a)|\b(lost|forgot)\b|can.t find my',
        'room_problem': r'broken|not working|(?:doesn|won).t (?:work|open|close|flush|lock|turn)|leak|dirty|blocked|clog|no (?:hot water|heating|air conditioning|power)|fault|can.t (?:open|close|lock)|dripp|overflow|sparks?|exposed wire|water.*ceiling|ceiling.*water',
    }
    rules['safety'] += '|' + electrical_hazard + r'|(?:glass|mirror)[^.!?]*shatter|slipped|nearly fell|loose railing|door won.t lock'
    rules['noise'] += r'|keep (?:it|the noise|their voices) down|(?:corridor|hallway)[^.!?]*(?:shout|yell)|can.t sleep[^.!?]*(?:next door|upstairs|corridor)|bass from (?:upstairs|next door|downstairs)'
    rules['lost_property'] += r'|did (?:housekeeping|anyone) find|has anyone handed (?:it|in) in'
    rules['late_arrival'] += r'|later than (?:we|I) said|running late|(?:arriv|check[ -]?in)[^.!?]*after (?:\d|midnight)|don.t give (?:our|my) room away'
    rules['refund'] += r'|should(?:n.t| not) have to pay|don.t think (?:we|I) should (?:have to )?pay|take .* off (?:the|our|my) bill'
    rules['room_problem'] += (
        '|' + electrical_hazard
        + r'|stopped working|no funciona|no hay agua caliente|pierde agua|muy poca agua'
        + r'|toilet[^.!?]*(?:keeps running|won.t stop|won.t flush|backed up)|(?:sink|shower|bath|drain)[^.!?]*(?:won.t drain|backed up)'
        + r'|shatter|loose railing|(?:socket|outlet|switch|light|lamp|heater|air conditioning|aircon|ac|shower|lock)[^.!?]*(?:is dead|keeps turning off|won.t switch on|won.t stay on|is stuck)'
    )
    topics = [topic for topic, pattern in rules.items() if re.search(pattern, text, re.I)]
    if 'refund' in topics and re.search(r'refund from (?:my|our) last hotel came through', text, re.I):
        topics.remove('refund')
    if not topics or re.search(r'\b(?:what time|where is|where can|how (?:do|can) I|is there|do you have)\b', text, re.I):
        topics.append('question')
    return topics


def action(path, body):
    try:
        result = api(path, body)
        if result.get('ok') is False or result.get('success') is False or result.get('error'):
            print('Action rejected', path, body, result, flush=True)
            return False
        return True
    except requests.RequestException as error:
        print('Action failed', path, body, error, flush=True)
        if path == '/reply' and error.response is not None:
            response = error.response
            if response.status_code == 409 or (
                response.status_code == 400
                and re.search(r'already (?:been )?(?:answered|replied)', response.text, re.I)
            ):
                return True
        return False


def ingest(event):
    global inspection, floor_closure
    kind, data, at = (event[key] for key in ('type', 'data', 'occurred_at'))
    bid, room = data.get('booking_id'), data.get('room')
    if kind in ('booking.created', 'booking.changed'):
        book.setdefault(bid, {}).update(data.get('booking', data.get('changes', data)))
    elif kind == 'booking.cancelled':
        waiting.pop(bid, None)
        book.setdefault(bid, {})['status'] = 'cancelled'
    elif kind == 'guest.arrived':
        waiting[bid] = minutes(at)
    elif kind == 'guest.checked_out':
        waiting.pop(bid, None)
        book.setdefault(bid, {})['status'] = 'checked_out'
        if room is not None:
            dirty[room] = minutes(at)
    elif kind == 'message.received':
        messages[data['message_id']] = (minutes(at), data, classify(data['text']))
    elif kind == 'cleaning.finished':
        dirty.pop(room, None)
    elif kind == 'repair.finished':
        repairing.discard(room)
        finished = minutes(at)
        last_repair_finished[room] = max(finished, last_repair_finished.get(room, -1))
        if room in repairs and repairs[room][1] <= finished:
            repairs.pop(room)
    elif kind == 'notice':
        parsed = inspection_notice(data['text'])
        closure = floor_closure_notice(data['text'])
        if parsed:
            inspection = parsed
        if closure:
            floor_closure = closure
        print('\nURGENT HOTEL NOTICE:', data['text'], flush=True)
        if not parsed and not closure:
            print('This notice needs a manual response through the documented hotel API.', flush=True)


def room_options(booking, rooms, blocked):
    return sorted(
        (room for room in rooms if suitable(booking, room, blocked)),
        key=lambda room: (room['floor'] == 1, rank[room['type']], room['room']),
    )


def move(bid, destination, source, now):
    if not action('/assign', {'booking_id': bid, 'room': destination['room']}):
        return False
    destination['occupied_by'] = bid
    if source is not None:
        source.update(occupied_by=None, clean=False)
        dirty[source['room']] = now
    return True


def match_rooms(arrivals, rooms, blocked):
    options = {bid: room_options(book.get(bid, {}), rooms, blocked) for bid in arrivals}
    owners = {}

    def find_room(bid, visited):
        for room in options[bid]:
            number = room['room']
            if number in visited:
                continue
            visited.add(number)
            if number not in owners or find_room(owners[number], visited):
                owners[number] = bid
                return True
        return False

    for bid in sorted(arrivals, key=lambda bid: (waiting.get(bid, -1), len(options[bid]))):
        find_room(bid, set())
    return {bid: number for number, bid in owners.items()}


def run_cycle():
    global cursor, last_report
    while True:
        page = api('/events?after=' + str(cursor))
        events = page['events']
        for event in events:
            event_id = event.get('event_id')
            if event_id and event_id in seen_events:
                continue
            ingest(event)
            if event_id:
                seen_events.add(event_id)
        following = page.get('next', cursor)
        if len(events) < 50 or following == cursor:
            cursor = following
            break
        cursor = following

    snapshot = api('/rooms')
    rooms = rows(snapshot, 'rooms')
    now = minutes(snapshot['hotel_time'])
    if any(not book.get(bid, {}).get('room_type') for bid in waiting) and (
        last_report is None or now >= last_report + 15
    ):
        refresh_bookings()
        last_report = now
    by_number = {room['room']: room for room in rooms}
    occupied = {room['occupied_by']: room for room in rooms if room['occupied_by']}
    inspection_rooms, inspection_deadline = set(), None
    if inspection and now < inspection[2]:
        inspection_rooms, inspection_deadline, _ = inspection
    blocked = set(inspection_rooms)
    if floor_closure:
        highest_open_floor, _ = floor_closure
        blocked.update(room['room'] for room in rooms if room['floor'] > highest_open_floor)

    # Queue repairs even when the reply request fails.
    for received, message, topics in messages.values():
        room = occupied.get(message.get('booking_id'))
        needs_repair = 'room_problem' in topics and not re.search(
            r'\bdirty\b', message['text'], re.I
        )
        if (
            room and needs_repair and room['room'] not in repairing
            and received > last_repair_finished.get(room['room'], -1)
        ):
            priority = (0 if 'safety' in topics else 1, received)
            number = room['room']
            repairs[number] = min(priority, repairs.get(number, priority))

    attempted_replies = set()
    for mid, (received, _, topics) in sorted(
        messages.items(), key=lambda item: item[1][0] + (30 if 'safety' in item[1][2] else 120)
    ):
        if 'safety' not in topics and received + 120 > now + 20:
            continue
        send_reply(mid, topics)
        attempted_replies.add(mid)

    if blocked:
        evacuees = [bid for bid, room in occupied.items() if room['room'] in blocked]
        for bid, number in match_rooms(evacuees, rooms, blocked).items():
            move(bid, by_number[number], occupied[bid], now)

    live_arrivals = []
    for bid, arrived in list(waiting.items()):
        if any(room['occupied_by'] == bid for room in rooms):
            waiting.pop(bid)
        elif now >= arrived + 30:
            print(f'Check-in window expired for booking {bid} at hotel minute {now}.', flush=True)
            waiting.pop(bid)
        elif book.get(bid, {}).get('status') != 'cancelled':
            live_arrivals.append(bid)
    for bid, number in match_rooms(live_arrivals, rooms, blocked).items():
        if move(bid, by_number[number], None, now):
            waiting.pop(bid)

    if not repairing and repairs:
        number = min(repairs, key=repairs.get)
        if action('/repair', {'room': number}):
            repairs.pop(number)
            repairing.add(number)

    available_cleaners = 2 - sum(bool(room['cleaner_inside']) for room in rooms)

    def clean_by(room):
        number = room['room']
        deadline = dirty.get(number, 6 * 60) + 240
        if number in inspection_rooms:
            deadline = min(deadline, inspection_deadline)
        for bid, booking in book.items():
            if (
                bid not in occupied
                and booking.get('status') not in ('cancelled', 'checked_out')
                and booking.get('arrival_time')
                and suitable(booking, room, set(), require_clean=False)
            ):
                arrival = waiting[bid] if bid in waiting else minutes(booking['arrival_time'])
                if bid in waiting or arrival >= now:
                    deadline = min(deadline, arrival + 30)
        return number not in inspection_rooms, deadline, dirty.get(number, 6 * 60), number

    for room in sorted(rooms, key=clean_by):
        if available_cleaners <= 0:
            break
        number = room['room']
        if room['occupied_by'] or room['clean'] or room['cleaner_inside'] or number in repairing:
            continue
        if action('/clean', {'room': number}):
            available_cleaners -= 1

    for mid, (_, _, topics) in list(messages.items()):
        if mid not in attempted_replies:
            send_reply(mid, topics)


def send_reply(mid, topics):
    lines = []
    if 'safety' in topics:
        lines.append('Please move away from the hazard to a safe place. I am escalating this for urgent manager attention.')
    if 'refund' in topics:
        lines.append('I will ask a manager to review your refund request.')
    if 'room_problem' in topics:
        lines.append('Thank you for reporting the room issue. We will look into it.')
    if 'noise' in topics:
        lines.append('Thank you for reporting the noise. We will look into the disturbance.')
    if 'late_arrival' in topics:
        lines.append('Thank you for letting us know about your late arrival. Please send your estimated arrival time if it changes.')
    if 'early_checkin' in topics:
        lines.append('Early check-in depends on whether a suitable room is ready when you arrive.')
    if 'lost_property' in topics:
        lines.append('Please share a description of the item and where you last saw it so we can help look for it.')
    reply = ' '.join(lines) or 'Thank you for your question. The front desk can help with the details.'
    if action('/reply', dict(message_id=mid, text=reply, topics=topics, escalate=bool({'safety', 'refund'}.intersection(topics)))):
        messages.pop(mid)


def main():
    s.headers['Authorization'] = 'Bearer ' + (os.getenv('HOTEL_API_KEY') or getpass('Hotel API key: '))
    print('Agent running. Watch for urgent hotel notices.', flush=True)
    initialized = False
    while True:
        try:
            status = api('/status')
            if status.get('finished') or status.get('day_finished') or status.get('status') == 'finished':
                print('Day finished', status, flush=True)
                return
            if not initialized:
                refresh_bookings()
                initialized = True
            run_cycle()
            time.sleep(.8)
        except requests.HTTPError as error:
            response = error.response
            if response is not None and response.status_code in (401, 403):
                raise SystemExit('The hotel API rejected the key. Check that it matches the trial page.')
            if response is not None and 'hotel day is over' in response.text.lower():
                print('The hotel day is over. See the trial page for the score.', flush=True)
                return
            print('Retrying after API error:', error, flush=True)
            time.sleep(1)
        except (requests.RequestException, KeyError, ValueError, TypeError) as error:
            print('Retrying after error:', error, flush=True)
            time.sleep(1)


if __name__ == '__main__':
    main()

