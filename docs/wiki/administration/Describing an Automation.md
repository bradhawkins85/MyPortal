# Describing an Automation

Instead of filling in the automation editor yourself, you can say what you want in plain English.

1. Go to **Automations → Actions → Describe an automation**. The same box is at the top of both
   *New event automation* and *New scheduled automation*.
2. Say when it should run and what it should do. For example: *When a new ticket mentions VPN, make
   it urgent and leave an internal note.*
3. Select **Fill in the form**. AI fills in the trigger, filters and steps.
4. Check it, change anything you like and select **Save automation**.

Nothing is saved until you save it, and the automation is off until you turn it on.

## The test run

Above the form, MyPortal shows how many of your last 500 tickets fit the filters, with a few examples.
The steps are not run. If the number is much higher or lower than you expect, change the filters before
you save. After saving, use *Simulate* or *Preview* in the automation's menu for the full list.

For events such as a reply or a mood change, the test compares the filters with each ticket as it is
now, so filters about the reply itself may show no matches.

## What to check

- **Still to do** lists settings the AI could not know, such as an address or a script, and anything you
  asked for that automations cannot do.
- The AI writes filters that must all be true. If you need "this or that", change *Match when* to
  **any of these is true**.
- If the AI names a trigger, field or action that MyPortal does not have, the answer is refused. It never
  drops a filter quietly.

Only super admins can use this. The box is hidden when AI is off. Requests appear as **Automation
drafts** in [LLM Usage](LLM%20Usage.md).
