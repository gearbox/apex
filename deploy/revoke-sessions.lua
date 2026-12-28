-- Run by restore.sh after the API has stopped. Ends every access token and content cookie issued so
-- far: they are JWTs, so clearing the database does not touch them.
-- The keys and values are those of TokenRevocationService.revoke_user_sessions.
-- ARGV[1]: seconds to keep a key. ARGV[2]: user ids, one per line. Returns the number of users.
local now = redis.call('TIME')[1]
local count = 0
for id in string.gmatch(ARGV[2], '%S+') do
  redis.call('SET', 'authrev:user:' .. id, now, 'EX', ARGV[1])
  count = count + 1
end
return count
