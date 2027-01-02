# HABITCG Telegram shop

A Telegram bot with a shop that opens inside Telegram. One program runs both.

## Go live

1. **Create the bot.** In Telegram, message @BotFather, send `/newbot` and follow the steps. It gives you a token. Keep it private: anyone who has it controls your bot.
2. **Put these files on a host** that can run a Dockerfile, gives you an `https://` address, keeps running all the time and has a permanent disk (often called a volume).
3. **Attach the disk at `/data`.** Products, orders and photos are kept there. Without it, they are lost at each restart or update.
4. **Enter the settings below** in the host's settings page, under "variables" or "environment", then start it.
5. **Open your bot and press Start.** Send `/id` to get your Telegram ID, put it in `ADMIN_IDS` and restart. A Manage tab then appears in your shop.

| Setting | What to enter |
| --- | --- |
| `BOT_TOKEN` | The token from @BotFather |
| `PUBLIC_URL` | The https address from your host |
| `ADMIN_IDS` | Your Telegram ID. For several people, separate with commas |
| `PAYNOW_ID` | Your PayNow mobile number, like `+6591234567`, or your UEN |
| `PAYNOW_NAME` | The name customers should see when paying |
| `SUPPORT_USERNAME` | The Telegram username customers can message for help |
| `UPDATES_CHAT_ID` | Optional. The group that gets order updates (see below) |

The host normally sets `PORT` itself. If it asks, the program uses 8080.

The shop refuses orders until both PayNow settings are filled in.

## Before you tell customers

- Place a small real order yourself. Check that the PayNow QR shows the right name and amount in your bank app, and that the money arrives.
- Each admin must press Start on the bot once, or Telegram won't deliver order alerts to them.
- Remove the sample products in the Manage tab.
- Check the delivery fee and shop terms in `shop.json`. They are placeholders.

## Day to day

- **New payment:** you get the screenshot in Telegram with Approve and Reject buttons. Check your bank first, because screenshots can be faked.
- **Approve** confirms the deposit and reserves the items. **Reject** cancels the order and puts the stock back.
- **Balance:** the customer pays it from their Orders tab and uploads another screenshot for you to approve. If they pay in cash, open the order in Manage and tap **Balance received**. Only then can you mark it sent. Rejecting a balance screenshot keeps the order open.
- **Products:** in the Manage tab, add one, paste a whole list with **Add a list**, edit or remove them. **Remove all sold out** clears everything at zero stock, except items held in an open order.
- **Tabs:** pick a tab on each product, or type a new name to make one. A tab shows once a product uses it. **Add a list** puts the whole list under one tab.
- **Bulk prices:** set them on each product. Customers only see them after entering your code, which you set in **Shop settings**. They enter it in Profile, or send `/code` and the code to the bot. Changing the code locks out everyone who used the old one.
- **Payment QR:** the main QR is in **Shop settings**. To give one product its own, open the product in Manage and upload it there. An order that mixes QRs shows the main one.
- **Shop notice:** the message at the top of the shop. Edit it in the Manage tab.
- **Invoices:** sent to the customer when they order and again when you approve payment. They can also send `/invoice` or `/history`, or look in the Orders tab.
- **Who has paid and what you owe:** send `/summary` to the bot.
- **Delivery options, terms, welcome message and payment time limit:** edit `shop.json`, then restart. If you change the time limit or the deposit, update the terms too. `deposit_percent` is 20; use 0 to take full payment. Changes affect new orders only.

## Meetup bookings

Customers tap **Book a meetup** or send `/book`, pick a slot and wait for your approval. Each slot is a group meetup with a limited number of places. They get reminders 24 hours and 1 hour before.

- Send `/admin`, or tap **Meetup admin** in the bot's menu, for everything you can change.
- **First:** open **Weekly schedule** and add your hours, like `12:00-18:00 @ Tampines East cap 5`. Until then customers see that there are no open slots.
- Shortcuts: `/agenda`, `/agenda tomorrow`, `/pending`, `/export`, `/block @username`, `/unblock @username`.
- Each morning at 9am Singapore time you get that day's agenda, if there are slots, bookings or requests waiting.
- **Cancel or reschedule an approved booking:** open the agenda for that day and tap it. You can just cancel, or cancel and ask the customer to pick a new time, with or without a reason.
- Blocking a day stops new bookings but doesn't cancel existing ones. Use **Broadcast to a slot** to tell those people.
- Bookings are in `meetup.db` on the `/data` disk, next to the shop's own data.

## Orders taken outside the bot, and the order list

- `/add` followed by your list adds them. Send `/add` on its own to see the format.
- `/list` shows who bought what. It also comes by itself at 12am Singapore time.

## Order updates for another bot

The shop can post every order change to a Telegram group: new order, customer says paid, deposit paid, paid in full, sent, unpaid, cancelled or rejected. Each update has the order number, customer, items, total and running totals. Addresses and phone numbers are left out.

1. Create a private group with you, your shop bot and your other bot.
2. In @BotFather, turn on **Bot-to-Bot Communication Mode** for both bots.
3. Make the other bot an admin in the group, and turn off its **Group Privacy** in @BotFather.
4. Send `/id` in the group. Put that number, including the minus sign, in `UPDATES_CHAT_ID` and restart.

The other bot's own program must also be able to handle messages from bots. "Customer says paid" is not proof of payment. Only "DEPOSIT PAID" and "PAID IN FULL" mean you confirmed it.

## Good to know

- Run only one copy at a time.
- Back up the `/data` disk. It holds customer names, addresses and payment screenshots, so keep it private.
- The deposit is a share of the whole total, including delivery.
- There is no time limit on the balance, and the bot doesn't send balance reminders.
- Refunds are done by you, outside the bot.
