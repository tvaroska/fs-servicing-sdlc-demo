import { readFileSync } from "fs";
import { join } from "path";
import { parse } from "yaml";

interface CustomerRecord {
  customer_id: string;
  username: string;
  password: string;
  full_name: string;
  email: string;
  phone: string;
  addresses: Array<Record<string, string>>;
  accounts: Array<Record<string, unknown>>;
}

function loadCustomers(): CustomerRecord[] {
  const yamlPath =
    process.env.CUSTOMERS_YAML_PATH || join(process.cwd(), "../config/customers.yaml");
  const content = readFileSync(yamlPath, "utf-8");
  const data = parse(content);
  return data.customers;
}

export async function POST(request: Request) {
  const { username, password } = await request.json();

  if (!username || !password) {
    return Response.json(
      { error: "Username and password required" },
      { status: 400 }
    );
  }

  const customers = loadCustomers();
  const customer = customers.find(
    (c) => c.username === username && c.password === password
  );

  if (!customer) {
    return Response.json(
      { error: "Invalid username or password" },
      { status: 401 }
    );
  }

  const { password: _, ...profile } = customer;
  return Response.json(profile);
}
