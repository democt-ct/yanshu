#!/bin/bash
cd /opt/lab-management || exit 1
git fetch origin main -q
LOCAL=$(git rev-parse HEAD)
REMOTE=$(git rev-parse origin/main)
if [ "$LOCAL" != "$REMOTE" ]; then
  echo "$(date)" >> /var/log/lab_autodeploy.log
  git reset --hard origin/main >> /var/log/lab_autodeploy.log 2>&1
  docker compose exec -T app alembic upgrade head >> /var/log/lab_autodeploy.log 2>&1
  docker compose up -d >> /var/log/lab_autodeploy.log 2>&1
fi
