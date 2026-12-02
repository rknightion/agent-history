-- Code Mode refuses a script auto mode cannot check (it holds a \uXXXX escape) before the classifier sees
-- it. Claude Code records that refusal as toolDenialKind 'permission-rule', which hid it among the permission
-- rules' own denials. The parser now stores it as 'automode-unchecked'; this reclassifies the rows already
-- indexed, the call and its denial event, without a parser version bump and a rebuild. Idempotent.
SET search_path = ah, public;

CREATE TEMP TABLE automode_unchecked ON COMMIT DROP AS
SELECT c.id, c.agent, c.call_uid
FROM ah.tool_call c
WHERE c.agent = 'claude' AND c.denial_kind = 'permission-rule'
  AND EXISTS (SELECT 1 FROM ah.tool_io i
              WHERE i.agent = c.agent AND i.call_uid = c.call_uid
                AND left(i.output_text, 51) = 'This code was NOT run. Auto mode could not check it');

UPDATE ah.tool_call c SET denial_kind = 'automode-unchecked'
FROM automode_unchecked u WHERE c.id = u.id;

UPDATE ah.session_event e SET value = 'automode-unchecked'
FROM automode_unchecked u
WHERE e.agent = u.agent AND e.kind = 'denial' AND e.value = 'permission-rule'
  AND e.event_uid = u.call_uid || ':denial';
