// ecosystem.config.cjs — konfigurasi PM2 untuk bypass-cf
//
// Pemakaian di VPS:
//   pm2 start ecosystem.config.cjs
//   pm2 logs bypass-cf
//   pm2 restart bypass-cf --update-env
//
// Catatan: instances HARUS 1 (mode fork), karena session cache & semaphore
// disimpan di memori proses. Jangan pakai mode cluster.
module.exports = {
  apps: [
    {
      name: "bypass-cf",
      script: "./start.sh",
      interpreter: "bash",
      cwd: __dirname,
      instances: 1,
      exec_mode: "fork",
      autorestart: true,
      restart_delay: 3000,
      max_restarts: 10,
      kill_timeout: 5000,
      time: true,
      env: {
        HEADLESS: "false",
        MAX_CONCURRENT: "1",
        PORT: "3003",
        AI_MODEL: "gpt-4o-mini",
        AI_TIMEOUT: "30",
        SESSION_TTL_S: "1500",
        PYTHONUNBUFFERED: "1",
      },
    },
  ],
};
