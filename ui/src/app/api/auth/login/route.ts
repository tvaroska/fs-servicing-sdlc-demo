import { POST as sessionPost } from "@/app/api/session/route";

export async function POST(request: Request) {
  return sessionPost(request);
}
