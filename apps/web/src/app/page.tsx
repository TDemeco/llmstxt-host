"use client";

import { useEffect, useState } from "react";

import { api } from "@/lib/api/client";

export default function Home() {
  const [status, setStatus] = useState("checking");

  useEffect(() => {
    api
      .GET("/api/health")
      .then(({ data, error }) => {
        setStatus(data?.status ?? error?.status ?? "unreachable");
      })
      .catch(() => {
        setStatus("unreachable");
      });
  }, []);

  return (
    <main className="flex min-h-screen items-center justify-center">
      <div className="text-center">
        <h1 className="text-3xl font-semibold">llms.txt platform</h1>
        <p className="mt-2 text-sm text-neutral-500">api status: {status}</p>
      </div>
    </main>
  );
}
