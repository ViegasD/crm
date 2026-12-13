import type { Metadata } from "next";
import WebchatWidget from "../widget";

export const metadata: Metadata = { robots: { index: false, follow: false } };

export default function JoinWebchat() {
  return <WebchatWidget join />;
}
