import type { ReactNode } from "react";
import "./globals.css";

export const metadata = {
  title: "Conductor",
  description: "Read-only view of the Conductor event log.",
};

export default function RootLayout({ children }: { children: ReactNode }) {
  return (
    <html lang="en">
      <body>
        <main>
          <p>
            <a href="/">Conductor</a>
          </p>
          {children}
        </main>
      </body>
    </html>
  );
}
