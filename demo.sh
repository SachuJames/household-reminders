#!/usr/bin/env bash
# Demo against a running API (uvicorn app.main:app or docker compose up).
set -e
B=http://localhost:8000

echo "== create user =="
USER=$(curl -s -X POST $B/v1/users -H 'Content-Type: application/json' \
  -d '{"name":"Asha","email":"asha@example.com"}')
echo "$USER"
UID_=$(echo "$USER" | python3 -c 'import sys,json; print(json.load(sys.stdin)["id"])')

echo "== add the cook's salary and the rent =="
curl -s -X POST $B/v1/obligations -H 'Content-Type: application/json' -d "{
  \"user_id\": $UID_, \"kind\": \"SALARY\", \"category\": \"cook\",
  \"payee_name\": \"Meena\", \"amount_paise\": 800000, \"due_day\": 5}"
echo
curl -s -X POST $B/v1/obligations -H 'Content-Type: application/json' -d "{
  \"user_id\": $UID_, \"kind\": \"BILL\", \"category\": \"rent\",
  \"payee_name\": \"Landlord\", \"amount_paise\": 2500000, \"due_day\": 10,
  \"reminder_offsets\": [5,2,0]}"
echo

echo "== materialise this month's occurrences and reminder jobs =="
curl -s -X POST $B/v1/scheduler/materialize
echo

echo "== what is coming up =="
curl -s "$B/v1/users/$UID_/upcoming?days=31"
echo

echo "== mark the first one paid, its pending reminders cancel themselves =="
OCC=$(curl -s "$B/v1/occurrences?user_id=$UID_" | python3 -c 'import sys,json; print(json.load(sys.stdin)["items"][0]["id"])')
curl -s -X POST $B/v1/occurrences/$OCC/mark-paid
echo
curl -s "$B/v1/reminder-jobs?status=CANCELLED"
echo
