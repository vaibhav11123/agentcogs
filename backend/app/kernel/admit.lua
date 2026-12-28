local spent_key, holds_key, exp_key, held_key = KEYS[1], KEYS[2], KEYS[3], KEYS[4]
local run_id = ARGV[1]
local estimate = tonumber(ARGV[2])
local ttl = tonumber(ARGV[3])
local budget = tonumber(ARGV[4])
-- A rebuild witnesses this customer-scoped token before its SQL snapshot.
redis.call('SET', KEYS[5], ARGV[5])
local now = tonumber(redis.call('TIME')[1])

local function parse_hold(raw)
  if raw == false or raw == nil then
    return nil, nil, nil
  end
  local s = tostring(raw)
  local a, b, c = string.match(s, '^(%-?%d+):([%w_]+):(%-?%d+)$')
  if a then
    return tonumber(a), b, tonumber(c)
  end
  return tonumber(s), 'reserved', 1
end

local dead = redis.call('ZRANGEBYSCORE', exp_key, '-inf', now)
for _, id in ipairs(dead) do
  local raw = redis.call('HGET', holds_key, id)
  local amt, state, fence = parse_hold(raw)
  if state == nil or state == 'reserved' then
    if amt ~= nil then
      redis.call('DECRBY', held_key, amt)
    end
    redis.call('HDEL', holds_key, id)
    redis.call('ZREM', exp_key, id)
  end
end

local spent = tonumber(redis.call('GET', spent_key) or '0')
local held_raw = redis.call('GET', held_key)
local held = tonumber(held_raw)
if held == nil then
  held = 0
  local vals = redis.call('HGETALL', holds_key)
  for i = 1, #vals, 2 do
    local amt = parse_hold(vals[i + 1])
    if amt ~= nil then held = held + amt end
  end
  redis.call('SET', held_key, held)
end
if held < 0 then held = 0 end

local own_raw = redis.call('HGET', holds_key, run_id)
local own_amt = 0
if own_raw then
  local a = parse_hold(own_raw)
  if a ~= nil then own_amt = a end
end
local held_for_decide = held - own_amt
if held_for_decide < 0 then held_for_decide = 0 end

local function decide(spent, held, estimate, budget)
  if budget < 0 then return 'ok' end
  if spent + held + estimate > budget then
    if spent + estimate > budget then return 'exceeded' end
    return 'busy'
  end
  if spent * 5 >= budget * 4 then return 'warn' end
  return 'ok'
end

local decision = decide(spent, held_for_decide, estimate, budget)
if decision == 'exceeded' or decision == 'busy' then
  return {decision, spent, held_for_decide}
end

local existing_raw = redis.call('HGET', holds_key, run_id)
local _, existing_state, existing_fence = parse_hold(existing_raw)
local fence = 1
local state = 'reserved'
if existing_fence ~= nil then
  fence = existing_fence
  if existing_state == 'executing' then
    state = 'executing'
  elseif existing_state ~= nil then
    state = existing_state
  end
end

if own_amt > 0 then
  redis.call('DECRBY', held_key, own_amt)
end
redis.call('HSET', holds_key, run_id, string.format('%d:%s:%d', estimate, state, fence))
redis.call('ZADD', exp_key, now + ttl, run_id)
redis.call('INCRBY', held_key, estimate)
local new_held = tonumber(redis.call('GET', held_key) or '0')
return {decision, spent, new_held}
-- SETTLE
local spent_key, holds_key, exp_key, settled_key, held_key = KEYS[1], KEYS[2], KEYS[3], KEYS[4], KEYS[5]
local actual = tonumber(ARGV[1])
local run_id = ARGV[2]
-- Even a settle without an existing hold invalidates an earlier rebuild.
redis.call('SET', KEYS[6], ARGV[3])
if redis.call('SET', settled_key, '1', 'NX') == false then
  return 0
end
local raw = redis.call('HGET', holds_key, run_id)
local amt = nil
if raw then
  local a = string.match(tostring(raw), '^(%-?%d+)')
  amt = tonumber(a or raw)
end
redis.call('HDEL', holds_key, run_id)
redis.call('ZREM', exp_key, run_id)
if amt ~= nil then
  redis.call('DECRBY', held_key, amt)
end
redis.call('INCRBY', spent_key, actual)
return 1
-- SWEEP
local holds_key, exp_key, held_key = KEYS[1], KEYS[2], KEYS[3]
local now = tonumber(redis.call('TIME')[1])
local function parse_hold(raw)
  if raw == false or raw == nil then
    return nil, nil, nil
  end
  local s = tostring(raw)
  local a, b, c = string.match(s, '^(%-?%d+):([%w_]+):(%-?%d+)$')
  if a then
    return tonumber(a), b, tonumber(c)
  end
  return tonumber(s), 'reserved', 1
end
local dead = redis.call('ZRANGEBYSCORE', exp_key, '-inf', now)
if #dead > 0 then redis.call('SET', KEYS[4], ARGV[1]) end
local n = 0
for _, id in ipairs(dead) do
  local raw = redis.call('HGET', holds_key, id)
  local amt, state, fence = parse_hold(raw)
  if state == nil or state == 'reserved' then
    if amt ~= nil then
      redis.call('DECRBY', held_key, amt)
    end
    redis.call('HDEL', holds_key, id)
    redis.call('ZREM', exp_key, id)
    n = n + 1
  end
end
return n
